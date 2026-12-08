# 存储过程性能（PRC）剧本

> 本文件各题沿用总览的统一环境，另有两条补充设定：业务库 `coredb` 的过程级统计开着（`track_functions = pl`）；
> 过程内语句（嵌套语句）的统计也开着（`track_stmt_stat_level` 设到能捕获嵌套语句，具体取值待核实），
> 所以过程里的每条 SQL 都有自己的 unique_sql_id、累计统计，单次超过 1 秒的也进语句执行历史。
> 过程里的 COMMIT 不作为 SQL 语句进语句统计（待核实）。
> 过程执行期间，`pg_stat_activity`、活跃会话样本里的 unique_sql_id 记的是顶层 CALL 还是正在执行的内层语句，待核实；
> 本文件按「query 列显示顶层 CALL、unique_sql_id 记内层语句」写，回放时同一题内保持一致。
> 实例启动时间（「自启动以来」的累计值按此起算）：PRC-1 为 11-01 00:20:13，PRC-2 为 11-03 00:31:47（都是月初例行维护重启，过程级统计随重启清零）；
> PRC-3 为 12-06 02:31:40（周日例行维护重启），PRC-4 为 11-29 03:10:22；PRC-5 见该题（统计计数器 12-03 23:31:12 清零）。

## PRC-1 基础 · 日终结算慢在一条走了新索引的关联语句

**题面**（提问时刻 T = 2026-12-07 周一 09:30）：「p_settle_daily 平时 12 分钟，今天跑了 38 分钟」
**类别**：分析 · 基础（180 秒）　**出口**：已确证

### 故障背景

`batch.p_settle_daily(p_date date)` 是日终结算过程，batch-svc（用户 `batch_user`）每天 01:00 调用（`CALL batch.p_settle_daily(trunc(sysdate) - 1)`，顶层 CALL 的 unique_sql_id `3518842067`），
结算前一自然日的交易。过程体 43 条语句，按步骤记为 S01–S43（骨架和关键语句正文见本题末尾「追问用的对象」）。
12-01～12-06 六次分别用时 11 分 52 秒、12 分 06 秒、12 分 14 秒、12 分 03 秒、11 分 58 秒、12 分 10 秒。
第 17 步 S17（unique_sql_id `2207341856`）把当日交易按账户汇总：

```sql
INSERT INTO batch.t_settle_acct_sum (settle_date, acct_no, txn_cnt, txn_amt, fee_amt)
SELECT v_date, d.acct_no, count(*), sum(t.txn_amt), sum(t.fee_amt)
  FROM batch.t_settle_acct d
  JOIN acct.t_acct_txn t ON t.acct_no = d.acct_no AND trunc(t.txn_date) = v_date
 GROUP BY d.acct_no;
```

`batch.t_settle_acct` 是第 5 步生成的当日参与结算账户清单（今天 1,189,453 行，表本体 92 MB）；`acct.t_acct_txn`（6 亿行，表本体 260 GB）单日交易约 620 万行。
库是 A 兼容模式，`date` 类型带时分秒，所以过程按 Oracle 习惯写成 `trunc(t.txn_date) = v_date`；原有表达式索引 `idx_acct_txn_date (trunc(txn_date))` 正好对得上这个写法。
12-06（周日）15:33:02–15:51:26，运维用 ops-tool（用户 `ops_admin`）为 query-svc 新上线的账户明细查询 `q_acct_detail`（unique_sql_id `1456092733`，按账号 + 日期区间取最近 50 笔）
在 t_acct_txn 上在线建了索引：`CREATE INDEX CONCURRENTLY idx_acct_txn_acct_date ON acct.t_acct_txn (acct_no, txn_date);`，大小 38.4 GB。
在线建不挡表上的增删改，代价是要扫两遍 260 GB 的表（先建索引，再补验证建索引期间的新增行），共用了 18 分 24 秒；建好之前索引是无效状态，优化器不用它。新索引的第二列是 `txn_date` 原值，S17 对它套了 `trunc()`，
所以 S17 用这个索引时只能按 `acct_no` 前缀探测：每户把全部历史明细取回来，再逐行按日期过滤。建索引前后没有对访问这张表的批量语句做计划回归。

### 时间轴

| 时刻 | 发生了什么 | 现象（可观测的数字） |
|---|---|---|
| 12-06 01:00:00（T−32 时 30 分） | 上一次结算，结算 12-05：6,104,377 笔交易、1,171,826 户 | 总 12 分 10 秒（730 秒）；S17 01:03:05–01:07:04，238.6 秒，哈希连接，物理读 142,318 块 |
| 12-06 15:33:02–15:51:26（T−17 时 57 分～T−17 时 39 分） | 在线建新索引：15:33–15:43 第一遍扫表建索引，15:43–15:51 第二遍扫表补验证；这段时间索引是无效状态 | t_acct_txn 的写入照常；IO 利用率从周日下午约 11% 升到约 62%；ops-tool 会话 18 分钟一直活跃 |
| 12-06 15:51:26 | 新索引建成，变为有效 | q_acct_detail 平均耗时 816.4 ms → 2.9 ms，白天每秒约 4.1 次 |
| 12-07 01:00:00（T−8 时 30 分） | 本次结算开始（会话 pid `140221608794880`），结算 12-06：6,296,140 笔（+3.1%）、1,189,453 户 | S01–S16 用时与昨天一致 |
| 01:03:11–01:33:08 | S17 改走嵌套循环：逐户按新索引的 `acct_no` 前缀探测 t_acct_txn，每户取回全部历史再按日期过滤 | 119 万次探测共取回 47,522,816 行（平均每户约 40 行），过滤后剩 6,296,140 行；S17 1,797.4 秒：CPU 176.5 秒、数据读 IO 1,608.3 秒，物理读 5,213,664 块（单次约 0.31 ms） |
| 01:20–01:45 | batch-svc 照常跑总账过账 `batch.p_gl_post`（噪声，每天此时都跑） | 同窗口 Top SQL 上榜，用时 25 分钟，与往常一致 |
| 01:38:20（T−7 时 52 分） | 结算结束 | 总 38 分 20 秒（2,300 秒）；其余 42 条合计 502.6 秒（昨天 491.4 秒） |
| 01:38:31–02:19 | 下游日报 `rpt.p_daily_report` 等结算完成后才开始，比平时晚 26 分钟 | 02:19 完成，离 06:00 的截止还早，无业务影响 |
| 09:30（T） | 用户提问 | 结算早已结束，库内此刻一切正常 |
| T～T+5 分 | 无变化。不处理的话，今晚 01:00 的结算会再用 38 分钟左右 | 各项指标保持正常基线 |

### 连带现象与保持正常的指标

- **跟着变的**：01:00–02:00 的 WDR 窗口里，S17 是耗时第一的语句，库级物理读比昨天同窗口多约 507 万块；01:03–01:33 磁盘 IO 利用率从夜间约 24% 升到约 57%；
  S17 的执行计划指纹在 12-07 01:00 这一小时变了；q_acct_detail 从 12-06 16:00 起变快（这是新索引的正面效果）。
- **建索引那 18 分钟**（12-06 15:33–15:51，周日下午低峰）：IO 利用率约 11% → 62%，t_acct_txn 写入照常，无业务影响。
  这段时间落在语句执行历史（7 天）、活跃会话样本（2 天）、WDR（8 天）的保留期内，模型查得到建索引这件事本身；
  但索引当时的无效状态没有任何历史留存，T 时它早已有效，这一段状态查不到，也不需要查。
- **保持正常的**：S17 以外 42 条语句的耗时、CPU、内存、锁、连接、主备延迟、自动清理；t_acct_txn 的统计信息（最后一次自动收集在 11-29 04:17:33，前后没变）。

### 诱饵与假象

- 同窗口里 `batch.p_gl_post` 的语句也在 Top SQL 前列，用时和往常一样，是噪声。
- 总时长涨了 3 倍，容易怀疑数据量：当日交易只比昨天多 3.1%，解释不了。
- 新索引让 q_acct_detail 快了约 280 倍，它是别的业务的刚需，不能为了结算一删了之。

### 根因

S17 的执行计划从哈希连接变成了嵌套循环。12-06 15:33–15:51 在线建的 `idx_acct_txn_acct_date` 让优化器认为逐户按 (acct_no, txn_date) 探测更便宜
（今天计划的估算总代价 2,307,442，昨天哈希连接计划 2,483,917）。但 S17 的日期条件套了 `trunc()`，新索引只能按 `acct_no` 前缀探测，
119 万次探测把这些账户的全部历史明细（约 4,752 万行）都取回来再过滤，这些行按账户散在 260 GB 的堆表各处，约 11% 要读盘，物理读 521 万块、单次约 0.31 ms，
S17 从 238.6 秒变成 1,797.4 秒，多出的 1,558.8 秒就是过程多出的 26 分 10 秒（1,570 秒）里的绝大部分，其余语句只多了 11.2 秒。
因果链：建新索引 → S17 改走新索引上的嵌套循环 → 日期条件用不上第二列，每户取回全部历史 → 521 万次随机读 → 过程多 26 分钟。
估算代价更低、实际更慢的原因是代价模型把这些堆页估成大多在缓存里（待核实）。

### 关键证据

1. 语句执行历史（7 天）：S17 在 12-01～12-06 每次 226–251 秒，12-07 为 1,797.4 秒；其余 42 条前后一致。【历史】
2. S17 的计划：12-06 为 `HashAggregate → Hash Join`，t_acct_txn 走 `idx_acct_txn_date`、估 605 万行，清单表全表扫描建哈希表；
   12-07 为 `HashAggregate → Nested Loop`，外层清单表全表扫描（估 119 万行），内层 `Index Scan using idx_acct_txn_acct_date`，
   `Index Cond: (acct_no = d.acct_no)`、`Filter: (trunc(txn_date) = v_date)`，每次估 5 行。【历史】
3. WDR 01:00–02:00 窗口：S17 数据读 IO 1,608.3 秒、物理读 5,213,664 块（单次约 0.31 ms），CPU 176.5 秒；
   12-06 同窗口数据读 IO 44.6 秒、物理读 142,318 块（同样约 0.31 ms），哈希连接分批落盘的临时文件读写约 50.1 秒，CPU 131.2 秒。【历史】
4. 近 48 小时的 DDL：`acct.idx_acct_txn_acct_date`，12-06 15:33:02 开始在线建、15:51:26 建完，建立者 `ops_admin`（`pg_object` 的 ctime 记的是开始建的 15:33:02 还是建完的 15:51:26，待核实；回放时 ctime 只取其中一个值，前后一致）。t_acct_txn 现有两个二级索引加主键，都有效。
   语句执行历史里有这条 `CREATE INDEX CONCURRENTLY`（ops_admin，15:33:02 开始，1,104.0 秒）；12-06 15:33:10–15:51:20 的活跃会话样本里都有这个 ops-tool 会话。【元数据】【历史】
5. 此刻对 S17 的查询部分取估算计划，仍是新索引上的嵌套循环（今晚不处理会重演）。【元数据】
6. 过程级统计：p_settle_daily 自 11-01 统计重置以来 37 次，总耗时 28,281.6 秒（平均 764.4 秒）。计数器只有累计值，看不出单次；剧本真相是本次 2,300 秒、其余 36 次 710–734 秒，单次要靠语句执行历史或 WDR 窗口拆。【计数器】

### 最终解决方案

- **止血（P0）**：结算已结束，现场不需要止血；要在今晚 01:00 前处理，以下由开发、DBA 人工执行，走变更：
  1. 推荐：给 S17 加执行计划提示，固定哈希连接或指定不用新索引（hint 写法待核实），随过程发版。只影响这一条语句，q_acct_detail 不受影响。
  2. 今晚来不及发版、且 query-svc 同意今晚退回 816 ms 时，才考虑结算前删除新索引、结算后低峰在线重建（约 18 分钟，要扫两遍 260 GB 的表，全程占 IO）。不推荐。
  两条都做不了，就按今晚结算再用约 38 分钟预估，日报顺延约 26 分钟，仍在 06:00 前完成。
- **根治（P1）**：
  - S17 改写：日期条件改成区间 `t.txn_date >= v_date AND t.txn_date < v_date + 1`，新索引两列都用得上，就算再走嵌套循环每户也只取当天几行；
    更稳的是先按日期取出当日交易（落一张当日交易的中间表），再与清单做哈希连接，不让计划在两种连接方式之间摇摆。
  - 变更规范：大表新建或删除索引前后，对访问这张表的 Top SQL 和批量过程语句做计划对比，有变化的评估后再上线。
- **验证**：今晚结算后查语句执行历史：S17 回到 Hash Join、约 240 秒；过程总时长回到 12 分钟左右；q_acct_detail 仍约 3 ms。
- **错误处置**：
  - 对 t_acct_txn 收集统计信息：计划变化不是统计信息引起的，没用；6 亿行的表收集一次还要消耗 IO。
  - 调大 work_mem：哈希连接本来就不慢，慢的是嵌套循环的随机读。
  - 不和 query-svc 沟通直接删新索引：q_acct_detail 会从 2.9 ms 退回 816 ms。
  - 归因到数据量增长：只多了 3.1%。

### 判分要点

- 必须：点名 S17（unique_sql_id 2207341856 或语句正文）；给出前后对比（238.6 秒 → 1,797.4 秒，占多出 1,570 秒里的 1,558.8 秒）；
  指出计划从哈希连接变为新索引上的嵌套循环；把计划变化对上 12-06 新建的 `idx_acct_txn_acct_date`
  （建索引时刻写 15:33 或 15:51 都算对：`pg_object` 的 ctime 记哪一个待核实）；
  处置区分「改 S17（推荐）」与「动索引（会伤 q_acct_detail）」，标明需人工执行。
- 加分：看出日期条件套了 `trunc()`、新索引只能按 `acct_no` 前缀探测，解释物理读为什么多。
- 扣分：归因到数据量或统计信息；建议 ANALYZE 或调 work_mem；不顾 q_acct_detail 直接删索引；只说过程慢、没落到具体语句；
  拿此刻的估算计划冒充当时执行的计划，不看执行历史。

### 追问用的对象（回放按此生成）

- 顶层调用：`CALL batch.p_settle_daily(trunc(sysdate) - 1)`，unique_sql_id `3518842067`，会话 pid `140221608794880`，01:00:00–01:38:20。
- t_acct_txn 的索引：主键 `pk_acct_txn (txn_id)`、表达式索引 `idx_acct_txn_date (trunc(txn_date))`、新索引 `idx_acct_txn_acct_date (acct_no, txn_date)`（在线建，12-06 15:51:26 起有效）；三个索引此刻都有效。
- S05（生成清单，unique_sql_id `2207341790`）完整正文：

```sql
INSERT INTO batch.t_settle_acct (settle_date, acct_no, branch_no, acct_type)
SELECT DISTINCT v_date, t.acct_no, NULL, NULL
  FROM acct.t_acct_txn t
 WHERE trunc(t.txn_date) = v_date;
```

- S17 正文见故障背景。其余语句给骨架：类型、对象、用途、12-07 耗时（秒）。回放时按骨架生成完整源码；单次超过 1 秒的进语句执行历史。
  12-06 各条耗时约为下表的 97.8%（42 条合计 491.4 秒）；标「<0.1」的 14 条合计约 0.1 秒。

| 步骤 | 类型 | 对象 | 用途 | 耗时 |
|---|---|---|---|---|
| S01 | SELECT … FOR UPDATE | batch.t_batch_ctl | 锁定当日结算批次、检查状态 | <0.1 |
| S02 | UPDATE | batch.t_batch_ctl | 批次状态置为「结算中」 | <0.1 |
| S03 | DELETE | batch.t_settle_acct | 清掉本结算日的旧清单（重跑用，平时 0 行） | <0.1 |
| S04 | DELETE | batch.t_settle_acct_sum | 清掉本结算日的旧汇总（同上） | <0.1 |
| S05 | INSERT … SELECT | batch.t_settle_acct ← acct.t_acct_txn | 生成当日参与结算账户清单（正文见上） | 61.8 |
| S06 | UPDATE … FROM | batch.t_settle_acct ← acct.t_account | 回填开户机构、账户类型 | 37.6 |
| S07 | DELETE | batch.t_settle_fee_tmp | 清空手续费临时表 | 0.9 |
| S08 | INSERT … SELECT | batch.t_settle_fee_tmp ← acct.t_acct_txn、batch.t_fee_rule | 按费率规则算当日手续费 | 54.2 |
| S09 | UPDATE | batch.t_settle_fee_tmp | 封顶、保底调整 | 6.3 |
| S10 | INSERT … SELECT | batch.t_settle_fee ← batch.t_settle_fee_tmp | 手续费落正式表 | 9.8 |
| S11 | SELECT INTO | batch.t_settle_fee | 核对手续费笔数、金额 | 1.4 |
| S12 | INSERT … SELECT | batch.t_settle_intbank ← trade.t_transfer | 汇总当日跨行转账轧差 | 28.7 |
| S13 | UPDATE | batch.t_settle_intbank | 按清算行合并 | 2.1 |
| S14 | INSERT | batch.t_settle_step_log | 记步骤日志（清单与手续费完成） | <0.1 |
| S15 | DELETE | batch.t_settle_acct_tmp | 清空账户临时表 | 0.6 |
| S16 | INSERT … SELECT | batch.t_settle_acct_tmp ← batch.t_settle_acct | 拆出对公、对私两组 | 3.2 |
| S17 | INSERT … SELECT | batch.t_settle_acct_sum ← batch.t_settle_acct、acct.t_acct_txn | 按账户汇总当日交易（本题） | 1,797.4 |
| S18 | UPDATE … FROM | batch.t_settle_acct_sum ← batch.t_settle_fee | 回填手续费 | 18.5 |
| S19 | SELECT INTO | batch.t_settle_acct_sum | 核对汇总户数与清单一致 | 1.7 |
| S20 | INSERT … SELECT | batch.t_settle_branch_sum ← batch.t_settle_acct_sum | 按机构汇总 | 7.9 |
| S21 | INSERT … SELECT | batch.t_settle_ccy_sum ← batch.t_settle_acct_sum | 按币种汇总 | 4.6 |
| S22 | INSERT | batch.t_settle_step_log | 记步骤日志（汇总完成） | <0.1 |
| S23 | UPDATE … FROM | acct.t_account ← batch.t_settle_acct_sum | 更新账户日终余额、最后结算日 | 108.7 |
| S24 | INSERT … SELECT | acct.t_acct_daily_bal ← acct.t_account、batch.t_settle_acct | 写账户日终余额快照 | 83.8 |
| S25 | SELECT INTO | acct.t_acct_daily_bal | 核对快照行数 | 2.8 |
| S26 | INSERT … SELECT | batch.t_gl_entry ← batch.t_settle_branch_sum | 生成总账分录 | 5.2 |
| S27 | UPDATE | batch.t_gl_entry | 科目映射 | 3.9 |
| S28 | SELECT INTO | batch.t_gl_entry | 借贷平衡检查 | 1.1 |
| S29 | INSERT … SELECT | batch.t_settle_exception ← batch.t_settle_acct_sum | 记录金额异常账户 | 4.4 |
| S30 | UPDATE | batch.t_settle_exception | 标注异常类型 | 0.3 |
| S31 | INSERT | batch.t_settle_step_log | 记步骤日志（入账完成） | <0.1 |
| S32 | DELETE | batch.t_settle_hist | 清理 90 天前的结算历史 | 22.8 |
| S33 | INSERT … SELECT | batch.t_settle_hist ← batch.t_settle_acct_sum | 当日汇总结果归档 | 19.6 |
| S34 | DELETE | batch.t_settle_fee_tmp | 清空临时表 | 0.7 |
| S35 | DELETE | batch.t_settle_acct_tmp | 清空临时表 | 0.5 |
| S36 | UPDATE | batch.t_batch_ctl | 记录结算笔数、金额 | <0.1 |
| S37 | INSERT | batch.t_settle_notify | 写下游通知（日报、对账） | <0.1 |
| S38 | SELECT INTO | batch.t_settle_acct_sum | 生成结算摘要 | 9.4 |
| S39 | INSERT | batch.t_settle_summary | 写结算摘要 | <0.1 |
| S40 | UPDATE | batch.t_batch_ctl | 批次状态置为「已结算」 | <0.1 |
| S41 | INSERT | batch.t_settle_step_log | 记步骤日志（全部完成） | <0.1 |
| S42 | SELECT INTO | batch.t_batch_ctl | 读取下一结算日 | <0.1 |
| S43 | UPDATE | batch.t_batch_ctl | 登记下一结算日待处理 | <0.1 |

## PRC-2 多因 · 计息过程：逐户处理加逐户同步提交

**题面**（提问时刻 T = 2026-12-04 周五 09:30）：「p_batch_interest 给 100 万账户计息要 3 小时，怎么优化？」
**类别**：分析 · 复合（300 秒）　**出口**：双根因

### 故障背景

`acct.p_batch_interest(p_date date)`，batch-svc（用户 `batch_user`）每晚 20:30 调用（`CALL acct.p_batch_interest(trunc(sysdate))`，顶层 CALL 的 unique_sql_id `2762049318`），
给计息账户（`int_flag = 'Y'`）按日计提利息。过程结构：

```
FOR r IN (SELECT acct_no, balance, rate_code FROM acct.t_account
           WHERE int_flag = 'Y' AND last_int_date < p_date) LOOP                 -- S1 游标  4121836590
    SELECT rate INTO v_rate FROM acct.t_int_rate
     WHERE rate_code = r.rate_code AND eff_date <= p_date
     ORDER BY eff_date DESC LIMIT 1;                                             -- S2  1873309421
    v_int := round(r.balance * v_rate / 360, 2);
    UPDATE acct.t_account SET accrued_int = accrued_int + v_int, last_int_date = p_date
     WHERE acct_no = r.acct_no;                                                  -- S3  2950177734
    INSERT INTO acct.t_int_detail (acct_no, int_date, balance, rate, int_amt)
    VALUES (r.acct_no, p_date, r.balance, v_rate, v_int);                        -- S4  3364402215
    COMMIT;                                                                      -- 每户提交一次
END LOOP;
```

实例 `synchronous_commit = on`，同步备是 db-standby1：每次提交都要等备机把日志落盘并回执，过程里平均每次约 5.57 ms。
这比白天联机提交平均的约 1.9 ms（统一环境基线）高：夜间这段时间批量集中（例如 22:00 的报文清理），日志量大，同步备落盘要排队（原因和量级都待核实）。
利率表 `acct.t_int_rate` 只有 2,140 行；`acct.t_int_detail` 按日写明细，约 9.3 亿行、表本体 410 GB。过程上线 3 年，计息账户从 30 万涨到 100 万，耗时跟着线性涨到 3 小时；
下游 01:00 的日终结算要等它完成，余量只剩约 1.5 小时。

### 时间轴（最近一次：12-03 晚）

| 时刻 | 发生了什么 | 现象（可观测的数字） |
|---|---|---|
| 12-03 20:30:00（T−13 时） | 过程开始（会话 pid `140219476231936`） | 游标 S1 打开；第一户提交时，游标剩下的约 100 万行被整个物化，S1 合计 118.4 秒（循环里提交会把游标结果物化，这是 PostgreSQL 的行为，GaussDB 是否相同待核实） |
| 20:32–23:30 | 逐户循环 1,004,317 次 | 每户约 10.8 ms：执行约 5.24 ms（S2 0.65 + S3 2.35 + S4 1.99 + 过程自身约 0.13 + 游标摊销 0.12）、提交等待约 5.57 ms |
| 22:00:14–22:19:20 | 例行清理过期报文 `batch.p_purge_msg_log`，删除 `log.t_msg_log` 中 3,812,406 行（噪声，每晚都跑） | WDR Top SQL 上榜一条 DELETE，1,146.3 秒，与往常一致 |
| 20:00–24:00 | 夜间联机交易照常 | 业务提交每秒约 80.6 次；同步备落盘延迟 0.3–1.6 MB，异步备 0.8–2.4 MB |
| 23:30:56（T−9 时 59 分） | 过程结束 | 总 10,855.8 秒（3 小时 0 分 56 秒） |
| 12-04 09:30（T） | 用户提问 | 过程没在跑，下一次 12-04 20:30 |
| T～T+5 分 | 无变化 | 各项指标保持白天正常基线 |

### 连带现象与保持正常的指标

- **跟着变的**（每晚过程运行期间都如此）：20:00–24:00 四个 WDR 窗口库级提交合计 2,164,957 次，其中过程 1,004,317 次、联机约 1,160,640 次；
  本地日志刷盘类的 IO 等待（事件名待核实）次数与提交数同量级；过程期间产生日志约 1.1 GB，主备延迟不受影响；该会话 3 小时内一直是活跃状态。
- **保持正常的**：CPU（夜间约 12%）、内存、锁等待（过程只锁自己正在处理的那一户）、连接数、检查点、自动清理、同步备的落盘延迟。

### 诱饵与假象

- S3（UPDATE）是过程里耗时最高的语句（2,361.9 秒），容易只盯着「UPDATE 慢、加索引」：它按主键更新，单次 2.35 ms 不异常，问题在调用了 100 万次。
- 过程内各条 SQL 合计只有 5,127.6 秒，剩下约 5,728 秒不在任何一条 SQL 里，Top SQL 里看不到，最容易漏。
- 22:00 的报文清理是每晚例行，和本题无关。

### 根因

两个独立的原因叠加成 3 小时：
1. **逐户处理**：游标逐户执行利率查询、UPDATE、INSERT，SQL 层共 300 万次调用，执行部分合计 5,261.8 秒（48.5%）。
2. **逐户提交加同步复制**：每户提交一次，1,004,317 次提交，每次等同步备落盘约 5.57 ms，合计 5,594.0 秒（51.5%）。

只改一处仍然慢：
- 只优化执行、不改提交：保留逐户循环和逐户提交，把利率表先读进内存数组去掉 S2，S3、S4 合成一条语句（UPDATE … RETURNING 接 INSERT），
  执行部分估算降到约 1,860 秒；但 100 万次提交等待 5,594 秒一秒不少，总时长约 2 小时 4 分（估算），光提交等待就有 1 小时 33 分，仍在 1.5 小时以上。
- 只改提交、不改执行：提交改成分批但仍逐户执行，约 1 小时 28 分（估算）。
两处都改，估算 10 分钟以内。

### 关键证据

1. 过程级统计：p_batch_interest 自 11-03 统计重置以来 31 次，平均每次约 10,815 秒；自身耗时等于总耗时（不调用别的过程）。【计数器】
2. WDR 20:00–24:00 窗口的过程内语句：S1 1 次 118.4 秒；S2、S3、S4 各 1,004,317 次，分别 652.7、2,361.9、1,994.6 秒（平均 0.65、2.35、1.99 ms）；
   合计 5,127.6 秒。调用次数正好等于计息账户数，说明是逐户处理。【历史】
3. 过程源码：游标循环里逐户 SELECT、UPDATE、INSERT、COMMIT。【元数据】
4. 提交方式：`synchronous_commit = on`，`synchronous_standby_names` 为 `dn_6002`（即 db-standby1，写法以 07-REP 为准），dn_6002 为同步状态。【元数据】【实时】
5. 窗口内提交数：过程运行的 3 小时比没有过程时多约 100 万次提交。【历史】
6. 拆账：过程总时长 10,855.8 秒减去 SQL 合计 5,127.6 秒，差额 5,728.2 秒，平摊到 1,004,317 次提交是每次约 5.7 ms，与一次同步提交的往返量级一致；
   差额里还含过程自身的循环开销（约 134 秒），现有数据分不出来。【计数器 + 推算】
7. 「等同步备落盘」这一等待的次数和耗时：现有等待事件脚本都排除了 STATUS 类，若这类等待归在 STATUS 里（待核实），窗口内取不到。【待补脚本】

### 最终解决方案

- **止血（P0）**：不需要现场止血，今晚照常执行。不要为提速临时改实例或会话的同步提交方式。
- **根治（P1）**：两项都要做，由开发改过程，测试环境验证后上线：
  1. 集合化分批：按账号区间每批 1 万户，用一条 `UPDATE … FROM`（关联利率表算息）和一条 `INSERT … SELECT` 处理整批；
     利率表只有 2,140 行，直接关联进来，去掉 100 万次 S2。A 兼容库也可以用 `BULK COLLECT … LIMIT` + `FORALL`。
  2. 提交粒度：每批提交一次，共约 100 次。中断后靠 `last_int_date < p_date` 条件重跑，不会重复计息。
  - 收益（估算，需测试环境实测）：执行 5–8 分钟，提交等待约 1 秒，合计 10 分钟以内。
  - 副作用：每批事务要持有 1 万户的行锁约 3–5 秒，夜间联机交易可能短暂等锁；批大小按测试结果调。
- **验证**：上线当晚查 WDR 窗口：S3、S4 的调用次数从 100 万降到约 100；库级提交比平时少约 100 万次；过程总时长降到 10 分钟级；主备延迟没有尖峰；
  抽查计息结果与旧版本逐户一致。
- **错误处置**：
  - 关掉同步复制，或在实例级把 synchronous_commit 改成 local / off：所有业务的数据保护一起降级，不可接受。
  - 只优化执行不改提交，或只改提交不改执行：分别仍要约 2 小时 4 分（至少 1 小时 33 分）、约 1 小时 28 分。
  - 给 t_account 加索引：S3 已经按主键更新，加索引只会让更新更慢。
  - 开多个会话按账号段并行：墙钟时间能缩短，但提交次数和备机压力不变，不是根治。

### 判分要点

- 必须：两个根因都点出并各给证据：逐户处理（调用次数等于账户数、SQL 合计约 5,128 秒）；逐户提交加同步复制（100 万次提交、差额约 5,728 秒、`synchronous_commit = on`）；
  说明只改一处的结果（只优化执行仍要 1.5 小时以上，光提交等待就有 5,594 秒；只改提交约 1 小时 28 分）；方案同时改处理方式和提交粒度，并交代可重跑；收益标「估算」。
  不要求解释单次提交 5.57 ms 为什么高于白天的约 1.9 ms。
- 扣分：只说一个根因；建议关同步复制或改提交方式参数；建议加索引或调 work_mem；忽略那 5,728 秒的差额；把估算收益写成实测。
- 如果最终不补「STATUS 类等待事件」脚本：提交等待只要求用拆账证明（过程总时长减 SQL 合计，再对上提交次数和同步配置），不要求给出等待事件名和次数。

## PRC-3 假象 · 日志表 INSERT 最慢，其实是同一过程被拉起了两份

**题面**（提问时刻 T = 2026-12-08 周二 09:40）：「p_sync_position 今天特别慢，里面那条写日志表的 INSERT 耗时最高，是日志表有问题吗？」
**类别**：分析 · 复合（300 秒）　**出口**：已确证

### 故障背景

`trade.p_sync_position(p_batch_date date)` 由库外的作业调度平台每天 09:00 经执行机 `sched-exec-01` 调用（应用 batch-svc，用户 `batch_user`，每个任务新建一个连接；
`CALL trade.p_sync_position('2026-12-08')`，顶层 CALL 的 unique_sql_id `1185530294`）。
它把上游 08:55 前装好的当日持仓变更同步进 `trade.t_position`：
- 变更表 `trade.t_position_chg` 只存当批；
- 今天 1,824,906 行，涉及 91,733 个资金账号；
- 上游按资金账号顺序装入。

过程逐行处理（其余对象见本题末尾「追问用的对象」）：

```
FOR r IN (SELECT fund_acct, sec_code, new_qty, new_avail, new_cost, chg_type
            FROM trade.t_position_chg WHERE batch_date = p_batch_date) LOOP     -- S1 2846130597，游标，没有 ORDER BY
    SELECT close_px INTO v_px FROM mkt.t_sec_quote
     WHERE sec_code = r.sec_code AND trade_date = v_prev_date;                     -- S2 1573902468，取昨收价
    SELECT fee_class INTO v_fee_class FROM trade.t_fund_acct
     WHERE fund_acct = r.fund_acct;                                                -- S3 3961247085，取账户费率类别
    -- 过程体内按费率类别、昨收价重算成本和市值（纯计算，不访问表；不读原持仓，所以重复执行结果相同）
    UPDATE trade.t_position SET qty = r.new_qty, avail_qty = r.new_avail, cost_amt = v_cost,
           mkt_val = v_mkt_val, sync_time = now()
     WHERE fund_acct = r.fund_acct AND sec_code = r.sec_code;                      -- S4 1290458817
    INSERT INTO log.t_pos_sync_log (batch_date, fund_acct, log_seq, sync_time)
    VALUES (p_batch_date, r.fund_acct, batch.f_next_serial('POS_SYNC'), now())
    ON DUPLICATE KEY UPDATE NOTHING;                                               -- S5 3077621904
    -- 唯一键 (batch_date, fund_acct)：每个资金账号每批只记一条，重复就跳过（写法待核实）
    -- 每 500 行提交一次；某 500 行出错时整段回滚并重做这一段（异常块与提交怎么配合，写法待核实）
END LOOP;
```

**S5 的流水号**由 `batch.f_next_serial` 取：
- 函数里只有一条 UPDATE（unique_sql_id `3304718826`）：`UPDATE batch.t_serial_ctl SET cur_val = cur_val + 1 WHERE serial_name = $1 RETURNING cur_val`。
- 每执行一次 S5，都要更新流水号表里 `POS_SYNC` 这同一行。重复跳过的那次也一样：VALUES 先求值，再判断键冲突。流水号允许有空洞。
- 这一行的锁一直持有到本批提交。单份运行时只有它自己取号，没有争用。

UPDATE 写的是绝对值、日志重复就跳过，所以过程被重复执行也不会算错数据。

**每行的工作量**（平时单份）：

| 步骤 | 每行耗时 |
|---|---|
| 游标取一行 | 0.012 ms |
| S2 | 0.121 ms |
| S3 | 0.094 ms |
| 过程体计算 | 0.523 ms |
| S4 | 0.198 ms |
| S5 | 0.081 ms（其中 f_next_serial 0.024 ms，它里面的 UPDATE 0.019 ms） |
| **合计** | **1.029 ms** |

- 每 500 行一次同步提交，约 1.9 ms；摊下来平均每行 1.033 ms，每秒约 968 行。
- 平时 09:00 开始，31 分钟左右跑完。12-07 跑了 1,802,477 行，09:00:00–09:31:02。
- 语句执行历史里，12-02、12-03、12-04、12-07 四个交易日的 CALL 分别用时 30 分 48 秒、31 分 12 秒、31 分 19 秒、31 分 02 秒。

**日志表** `log.t_pos_sync_log`：
- 36,512,408 行，6.2 GB（表 4.1 GB、索引 2.1 GB）；
- 唯一索引 `uk_pos_sync_log(batch_date, fund_acct)`，另有 `idx_pos_sync_log_time(sync_time)`；
- 每晚 23:00 删 400 天前的日志；死元组 0.3%，最近一次自动清理 12-07 23:12；一切正常。

本题实例 12-06 02:31:40 例行维护重启，「自启动以来」的累计值只含 12-07 和今天两次运行。

### 时间轴

| 时刻 | 发生了什么 | 现象（可观测的数字） |
|---|---|---|
| 08:40–08:55（T−60～T−45 分） | 上游清空并装入当日变更 1,824,906 行；该表统计信息还是昨天那一批 | — |
| 09:00:00（T−40 分） | 调度拉起第一份 A：pid `140207720531712`，`CALL trade.p_sync_position('2026-12-08')`。按旧统计信息，今天的批次日期超出直方图，估 1 行，游标走了 `idx_pos_chg_date_sec(batch_date, sec_code)`，按证券代码顺序处理 | 每秒约 968 行，和平时一样。这批变更和要改的持仓都在缓存里，处理顺序几乎不影响每行耗时 |
| 09:03:10 | 自动收集了 t_position_chg 的统计信息 | — |
| 09:04:30 | 调度平台检查执行机心跳超时（调度侧故障），判 A 失败并自动重试 | 库内看不到 |
| 09:05:00（T−35 分） | 第二份 B：pid `140207719483136`，同一执行机、同一用户、同一条 CALL、同一入参。统计信息已更新，B 的游标走全表扫描，按资金账号顺序处理 | A 此时已处理 290,474 行（15.9%），已给 72,512 个资金账号（79.0%）写过日志 |
| 09:05 起 | 两份在取流水号上按批轮流：持号的一方跑完这一批 500 行并提交（约 0.52 秒）；等号的一方在 S5 里等它提交，等在对方的事务号上；然后对调。B 的 S5 绝大多数是重复跳过（账号已被 A 写过），但跳过前已经取号，照样排队 | 任一时刻恰好一方在等，单次等待最长约 0.51 秒，方向约每 0.52 秒翻一次；两份各剩一半速度，每秒约 485 行 |
| 09:17:42、09:33:09 | 两次死锁：等号的一方刚改了新一批的第 1 行持仓（S4），持号的一方这一批恰好也要改这一行（两份顺序不同才会撞上），成环。等号方等满死锁检测时间（`deadlock_timeout` 1 秒，待核实）后被选中报死锁；过程的出错处理回滚本批（此时本批只做了这 1 行），再从本批第一行重做，重做时照样先排队取号。持号方在 S4 上分别等了 0.74、0.92 秒，对方一回滚就继续 | 第一次 A 被回滚，第二次 B 被回滚；库级死锁计数 +2。每次等号撞上的概率约 500 ÷ 182 万，35 分钟期望约 1 次，属偶发 |
| 09:25 起 | order-svc 成交回报更新持仓（`UPDATE trade.t_position SET qty = qty - $1 …`，unique_sql_id `2671093345`），偶尔碰上两份过程未提交的行 | 到 T 等锁 6 次，每次 0.1–0.9 秒（平时每天 0–3 次，都在过程 09:31 收尾前）；平均耗时 0.31 ms 看不出变化，无报错 |
| 09:31:07 | acct.t_account 上一对 3.1 秒就结束的正常行锁等待（两笔同账户转账，噪声） | 锁等待列表里短暂多 1 条 |
| 09:40（T） | 用户提问 | A 已处理 1,308,000 行（71.7%），B 1,017,909 行（55.8%）。本批日志已写 90,909 条：A 写 86,948 条，B 只写了 3,961 条，B 执行的 1,017,909 次 S5 里 99.6% 是跳过。此刻 A 在等 B，已等 0.42 秒 |
| T～T+5 分 | 不处置：继续按批轮流 | T+5：A 1,453,500 行（79.6%），B 1,163,416 行（63.8%）。照此 A 约 09:57:45 跑完，之后 B 独自全速，约 10:02:45 跑完 |

### 连带现象与保持正常的指标

- **跟着变的**：
  - 锁等待类的等待时间：09:05 起每秒多约 1 秒（任一时刻恰好一方在等），到 T 多出约 2,098 秒。
    按一小时算最多多出约 3,600 秒，基线约 12,280 秒，仍排在轻量级锁（约 18,630 秒）之后，不是第一大等待类。
    WDR 整点快照 10:00 才出，T 时最新一份是 08:00–09:00，还看不到这部分。
  - `gs_asp` 里这两个会话的锁等待样本持续出现；库级死锁计数 +2、回滚数 +2。
  - 过程会话数从平时的 1 个变成 2 个，batch-svc 连接数多 1。
- **保持正常的**：
  - 日志表的大小、索引、死元组。
  - 流水号表：`POS_SYNC` 这一行两份合计每秒约 970 次更新，和平时一份一样。
  - 提交次数：两份合计每秒约 1.9 次批量提交。
  - CPU 约 33%：两份轮流跑，合计仍只占约一个核。
  - IO、内存、主备延迟、检查点，其他应用的 SQL 耗时。

### 诱饵与假象

- 用户和语句统计都指向日志表的 INSERT：S5 是过程里耗时最高的语句，但今天的耗时里 91.7% 是锁等待，CPU 和读盘很少；日志表本身一切正常。
- 等待落在 S5 调用的 f_next_serial 里那条更新 `batch.t_serial_ctl` 的 UPDATE 上，看着像「流水号表是热点」。
  但单份运行时取号没有任何争用：12-07 这条 UPDATE 平均 0.019 ms、锁等待 0。热点只是因为同时有两份在取。改用序列是好的根治项，不是根因。
- 锁等待对的双方都是 batch-svc、都在跑同一条 CALL，方向一会儿 A→B、一会儿 B→A，看上去像「过程自己挡自己」。要看出这是两个不同会话、两份同样的调用。
- 两份的事务都很短（每批一个事务，不到 1.1 秒），按事务开始时间排的长事务检查查不出异常；要看 CALL 的开始时间，才看得出两份都跑了半个多小时。
- 09:31 那对 3 秒的行锁等待是噪声；order-svc 的零星等锁是下游影响，不是源头。

### 根因

调度平台心跳检查故障，把还在正常运行的 A 判为失败并自动重试，09:05 又拉起了同一过程、同一入参的 B。

- 两份同时跑时，S5 每执行一次都要经 f_next_serial 更新流水号表里 `POS_SYNC` 这同一行。这一行被谁未提交的批次锁着，另一份就要等对方整批提交。
- 于是两份按批轮流，各剩一半速度。
- 两份按不同顺序处理同一批持仓，偶尔在同一条持仓上成环，死锁后回滚重做。

一句话：两份同时跑，在取流水号上串行，各自只剩一半速度；INSERT 本身和日志表都没有问题。
INSERT 不慢，慢在等对方提交：S5 今天 09:00 以来 2,282.5 秒，其中锁等待 2,094.1 秒（91.7%）。
因果链：调度误判 → 重复拉起 → 两份轮流等流水号 → INSERT 耗时暴涨、整体速度减半。

### 关键证据

1. **正在跑的会话**【实时】
   - 两个 batch-svc 会话执行同一条 `CALL trade.p_sync_position('2026-12-08')`，连接建立和 CALL 开始时间分别为 09:00:00、09:05:00，来源同为执行机 sched-exec-01。
   - 两个会话的当前事务都只开始了不到 1.1 秒。
   - 会话的查询列显示的是顶层 CALL（待核实）。
2. **锁等待关系**【实时】
   - 任一时刻恰好一方在等：等待方在 S5 的 VALUES 里调用 f_next_serial，执行其中的 UPDATE 时排队，等对方的事务号（ShareLock，锁类型 transactionid）。
   - 锁对象：流水号表 `batch.t_serial_ctl` 里 `serial_name = 'POS_SYNC'` 那一行；持锁方是另一份过程，它这一批第一次取号时锁住这一行，到本批提交才放。
   - T 时 A 等 B，已等 0.42 秒；隔几秒再查，方向可能已经翻转。
3. **活跃会话样本**（09:05:10–09:40:00，共 210 个落表样本）【历史】
   - A 等 B 106 个，B 等 A 103 个，1 个恰好落在交接的瞬间、没有一方在等。
   - 等待的语句都是 3304718826，即最内层正在执行的那条（内核若记的是 S5，就记 S5，待核实）。
   - 同一样本里，另一份是活跃、在 CPU 上。
4. **语句执行历史**（单次超过 1 秒的）【历史】
   - 09:05 起只有 2 条 S5（连同它内层的 UPDATE），即 09:17:42、09:33:09 两次死锁：各等约 1.0 秒后以死锁报错结束（报错的执行是否落历史，待核实）。
   - 其余每次等待不超过 0.51 秒，进不了历史。12-07 没有。
5. **语句累计统计**（自 12-06 02:31:40 起）【计数器】
   - S5：4,128,386 次、2,428.5 秒，锁等待 2,094.1 秒（86.2%），是过程里累计耗时最高的语句。
     - 今天 09:00 以来：2,325,909 次、2,282.5 秒（锁等待占 91.7%，CPU 与读盘约 188 秒）。
     - 12-07 一次：1,802,477 次、146.0 秒，锁等待 0。
     - 两次死锁报错的那 2 次执行不计入（待核实）。
   - 内层 UPDATE（3304718826）：累计 2,172.6 秒，锁等待 2,094.1 秒。
   - S4：累计 819.1 秒，排第二。
   - 过程级统计里，`batch.f_next_serial` 累计 4,128,386 次、2,193.2 秒。
6. **库级死锁计数**：自启动以来 3 次【计数器】
   - 12-07 14:22 一次，是 trade-svc 两笔转账的正常偶发；
   - 今天 09:17:42、09:33:09 两次。
7. **日志表画像**：行数、大小、死元组、索引都正常，近 30 天没有任何 DDL。【元数据】
8. **统计信息**：t_position_chg 09:03:10 自动收集过，解释了两份游标的计划和处理顺序为什么不同。【元数据】

### 最终解决方案

- **止血（P0）**：以下需人工执行。
  1. 先请调度管理员在调度平台把这个任务置为人工处理、关闭自动重试，防止再拉起第三份（库外操作）。
  2. 推荐取消 A 的 CALL（pid 140207720531712）。
     - 理由：调度平台已把 A 判为失败，正在跟踪的是 B。
     - 取消 A 只回滚它当前这一批（不到 500 行）。已提交的部分与 B 要写的值相同（UPDATE 写绝对值、日志重复就跳过），不留错误数据。
     - B 不再等号，剩余 806,997 行按平时速度约 14 分钟跑完，调度平台照常收到 B 的成功。
     - 取消 A 后若 1 分钟内会话不退出，再结束该会话。
  3. 也可以反过来只留 A（取消 B）：A 剩 516,906 行、约 9 分钟跑完，但要在调度平台手工改任务状态。
  4. 两种都比不处置快：不处置的话一直互等，A 约 09:58、B 约 10:03 才结束。
- **根治（P1）**：
  - 过程开头加防重入：按「过程名 + 批次日期」抢一把咨询锁，或在批次控制表上锁本批那一行并设不等待；抢不到就报「已有实例在运行」直接退出。
  - 调度侧：心跳超时不等于失败；重试前先确认上一实例已结束（执行机进程、数据库里同一任务的会话）。
  - 取号改用序列，或只在真正插入日志时才取号，去掉每行都要更新同一行的写法。
  - 游标加 `ORDER BY fund_acct, sec_code`，顺序固定，万一并发也不会在持仓行上成环。
- **验证**：
  - 执行这条 CALL 的会话只剩 1 个，锁等待、死锁计数不再增长，S5 单次回到约 0.08 ms；
  - 过程结束后 t_position 今日同步行数 1,824,906，日志表本批 91,733 行（每个资金账号一条）；
  - order-svc 等锁回到每天 0–3 次。
- **错误处置**：
  - 优化、清理、重建日志表或它的索引：日志表没问题，没用。
  - 两份都取消再重跑：已提交的数据不会错，但重跑要把 182 万行从头再过一遍，约 31 分钟，比只留一份（9–14 分钟）和不处置（约 10:03 结束）都晚；
    调度重试没关的话，还会再拉起两份。
  - 只按「流水号热点」处理（改序列、拆行）：正在跑的过程改不了，而且单份运行本来没有争用，治标不治本。
  - 调大死锁检测时间或锁等待超时：解决不了轮流等，成环时还会多僵持。
  - 只看 S5 的执行计划：计划没问题，慢在锁上。

### 判分要点

- 必须：
  - 发现有两个会话在跑同一过程、入参相同（pid、开始时间 09:00 / 09:05）。
  - 说明 INSERT 的耗时几乎全是锁等待、等的是另一份过程。今天的增量约 92%；按累计口径约 86%，也算对。
  - 根因落到重复调度：两份同时跑，在取流水号上串行，各自只剩一半速度；INSERT 本身和日志表都没有问题。
  - 处置先关调度重试，再只保留一份。说明保留哪份（A、B 都可以，要给理由）、为什么数据不会错，并标需人工执行。
  - 根治有防重入。
- 不要求：说出死锁次数，或解释每次等待为什么不超过 0.52 秒。
- 扣分：
  - 认定日志表有问题，或建议优化日志表。
  - 只说「有锁等待」或只说「流水号热点」，不指出两份重复执行。
  - 建议两份都杀了重跑。
  - 建议调大超时参数。
  - 处置不提调度重试。

### 追问用的对象（回放按此生成）

- **顶层调用**：`CALL trade.p_sync_position('2026-12-08')`，unique_sql_id `1185530294`。
  - A：pid 140207720531712，连接与 CALL 都始于 09:00:00；
  - B：pid 140207719483136，始于 09:05:00；
  - 两个会话都来自执行机 sched-exec-01，用户 batch_user，应用 batch-svc。
- **会话里的语句标识**：查询列显示顶层 CALL；unique_sql_id 按文件头约定记最内层正在执行的语句。
  等号时是 3304718826；在跑的一方是它当时执行的那条（多半是 S2、S3、S4；在过程体计算时记什么，待核实）。
- **两份的事务**：每批一个事务，开始时间都在 1.1 秒以内。
  - 回滚风险查询看持号方：未提交的是本批已做的持仓更新（0–500 行）、本批真正新插的少量日志和流水号 1 行，挡着对方 1 个。
  - 看等号方：只改了 1 行持仓，挡着 0 个。
- **函数 f_next_serial**：

```sql
CREATE OR REPLACE FUNCTION batch.f_next_serial(p_name varchar) RETURN bigint AS
  v_val bigint;
BEGIN
  UPDATE batch.t_serial_ctl SET cur_val = cur_val + 1, upd_time = now()
   WHERE serial_name = p_name
  RETURNING cur_val INTO v_val;                                   -- 3304718826
  RETURN v_val;
END;
```

- **流水号表** `batch.t_serial_ctl`：各批量作业的流水号都在这里，37 行，表本体 3 个数据页。

```sql
CREATE TABLE batch.t_serial_ctl (
  serial_name varchar(32)  NOT NULL,      -- 流水号名，本题那一行是 'POS_SYNC'
  cur_val     bigint       NOT NULL,      -- 当前值，每取一次加 1
  remark      varchar(100),
  upd_time    timestamp    NOT NULL,
  CONSTRAINT pk_serial_ctl PRIMARY KEY (serial_name)
);
```

  - `POS_SYNC` 这一行 09:00 时 cur_val 为 742,316,905，每执行一次 S5 加 1（随批次回滚的不算）；
  - 更新频繁，死元组在几十到几百之间跳动，页内清理和自动清理随时回收；
  - 其他流水号今天正常。
- **游标的计划**：
  - A：`Index Scan using idx_pos_chg_date_sec on t_position_chg`，估 1 行；
  - B：`Seq Scan on t_position_chg`，估 1,824,906 行。
  - 现在再取这条游标的计划，得到的是 B 的那种。

## PRC-4 连锁 · 月报慢在一个整月没收集过统计信息的分区

**题面**（提问时刻 T = 2026-12-03 周四 10:00）：「p_report_month 代码没改、数据只多了 5%，上月 20 分钟，这个月 2 小时」
**类别**：分析 · 复合（300 秒）　**出口**：已确证

### 故障背景

`rpt.p_report_month(p_month varchar)` 每月 1 号 01:00 由 batch-svc 调用（`CALL rpt.p_report_month(to_char(add_months(sysdate, -1), 'yyyymm'))`，顶层 CALL 的 unique_sql_id `4029716583`），
生成上月月报，过程体 9 条语句（完整源码见本题末尾「追问用的对象」）。第 4 步 S4（unique_sql_id `1638824097`）取上月对公转账明细，
带上账户所属机构、账户等级和月报项目写入月报表：

```sql
INSERT INTO rpt.t_report_month (rpt_month, branch_id, cust_level, payer_acct, trans_id, trans_date, amount, channel, rpt_item)
SELECT p_month, a.branch_id, a.cust_level, t.payer_acct, t.trans_id, t.trans_date, t.amount, t.channel, m.rpt_item
  FROM trade.t_transfer t
  JOIN acct.t_account a     ON a.acct_no = t.payer_acct
  JOIN rpt.t_rpt_item_map m ON m.summary_code = t.summary_code
 WHERE t.trans_date >= v_begin AND t.trans_date < v_end
   AND t.biz_type IN ('02', '05');
```

`rpt.t_rpt_item_map` 是交易摘要码到月报项目的码表，2,014 行、表本体约 0.2 MB，只有主键 `pk_rpt_item_map (map_id)`，关联键 `summary_code` 上没有索引。
有统计信息时这三张表走哈希连接，码表只建一次哈希表，没有索引也无所谓。

`trade.t_transfer` 按月自动扩展分区（interval），现有 37 个分区（2023-12 至 2026-12），约 8.15 亿行、表本体 400 GB；11 月分区在 11-01 00:00 写入第一笔时自动建出，
整月写入 22,817,436 行（10 月 21,709,662 行，多 5.1%），其中对公转账 6,013,775 行。
这张表的统计信息按整表收集，自动收集的触发阈值是 50 + 0.1 × 786,402,117 ≈ 7,864 万行变更；最近一次自动收集在 10-27 03:12:40，此后累计变更约 2,870 万行，没到阈值，
所以 11 月分区从建出到现在从没被收集过统计信息。12 月分区同样没有。

### 时间轴

| 时刻 | 发生了什么 | 现象（可观测的数字） |
|---|---|---|
| 10-27 03:12:40（T−37 天） | t_transfer 最后一次自动收集统计信息，10 月分区当时约 1,880 万行 | — |
| 11-01 00:00 | 11 月分区自动建出，之后整月写入，一直没有统计信息 | — |
| 11-01 01:00–01:20 | 上一次月报（10 月），S4 走哈希连接 | 总 20 分 26 秒，S4 约 304 秒。已超出语句历史 7 天、WDR 8 天的保留期，模型查不到 |
| 12-01 00:00 | 12 月分区自动建出 | — |
| 12-01 01:00:00（T−2 天 9 时） | 本次月报开始（会话 pid `140226981357312`），前 3 步用时正常 | — |
| 01:05:12–02:50:31 | S4：优化器把 11 月分区估成 1 行，选了嵌套循环：实际 6,013,775 行逐行按主键探测 t_account，每一行还要把物化在内存里的 2,014 行码表从头比一遍 | S4 6,319.0 秒 = CPU 5,898.4 秒（其中和码表的约 121 亿次比较约 5,690 秒，单次约 0.47 µs，量级待核实）+ 数据读 IO 312.6 秒 + 其余（写日志等）108.0 秒；单核持续忙，整机 CPU 只多约 1.6 个百分点 |
| 01:20–01:45 | `batch.p_gl_post` 照常运行（噪声） | — |
| 02:10–02:31 | 自动清理处理 `log.t_msg_log`（噪声，例行） | — |
| 03:00:41（T−2 天 7 时） | 月报结束 | 总 7,241 秒（2 小时 0 分 41 秒），S4 以外 8 条合计 922 秒，与上月相当 |
| 12-03 10:00（T） | 用户提问 | 库内一切正常；11 月、12 月分区仍没有统计信息 |
| T～T+5 分 | 无变化。若不处理：11 月月报一旦重跑会同样慢；01-01 跑 12 月月报会重演 | 各项指标保持正常基线 |

### 连带现象与保持正常的指标

- **跟着变的**：WDR 02:00–03:00 窗口里 S4 以 6,319 秒排第一（语句结束时才计入统计，所以 01:00–02:00 窗口看不到它，待核实）；
  t_account 主键索引的逻辑读在该窗口暴涨（600 万次探测，几乎都命中缓存）；码表物化后在会话内存里反复扫，不再产生逻辑读和物理读（待核实）；
  月报会话 2 小时一直活跃，S4 期间活跃会话样本里这个会话一直是 CPU 上运行、没有等待。
- **保持正常的**：S4 以外 8 条语句、IO、内存、锁、连接、主备延迟；t_account 的统计信息（11-30 自动收集过）；其他访问 t_transfer 的联机查询（按主键或账号走索引，不受行数估算影响）。

### 诱饵与假象

- 用户强调「代码没改、数据只多 5%」，容易往硬件变慢、IO 变差上想：S4 以外的 8 条语句用时和上月一样，IO 也正常。
- 表级统计信息看着「挺新」（一个多月前），不细看会以为不缺统计信息；缺的是 10-27 之后才有数据的 11 月分区。
- 上月的执行记录已过保留期，无法直接对比上月计划；本月的原因靠本月的计划与统计信息就能确证。

### 根因

链条：t_transfer 的统计信息按整表阈值触发，8 亿行的表要累积约 7,864 万行变更才会自动收集一次 → 10-27 之后没再收集，11-01 新建的 11 月分区整月没有统计信息 →
S4 把 11 月分区估成 1 行（GaussDB 对无统计信息分区的估算方式待核实）→ 选嵌套循环，码表放在内层物化 → 实际 6,013,775 行，每行都把 2,014 行码表比一遍，
约 121 亿次比较、约 5,690 秒 CPU → S4 从约 5 分钟变成 1 小时 45 分，过程从 20 分钟变成 2 小时。
上月 10 月分区在 10-27 被收集过（约 1,880 万行），估算接近实际，所以走的是哈希连接。

### 关键证据

1. 语句执行历史（12-01 01:00–03:00）：S4 单次 6,319.0 秒，CPU 5,898.4 秒，扫描返回 22,817,436 行、按索引取 6,013,775 行；
   其余 8 条合计 922 秒：S3 311.5 秒，S5、S6、S7 分别 412.6、98.4、61.7 秒，S8 37.2 秒，S1、S2、S9 都不到 1 秒（不进历史）。【历史】
2. S4 当时的计划：`Insert → Nested Loop (rows=1)`，`Join Filter: (m.summary_code = t.summary_code)`；
   外层 `Nested Loop (rows=1)`：`Partition Iterator (Selected Partitions: 36) → Partitioned Seq Scan on t_transfer (rows=1)`，内层 `Index Scan using pk_t_account`；
   最内层 `Materialize → Seq Scan on t_rpt_item_map (rows=2014)`。【历史】
3. 此刻对 S4 的查询部分取估算计划，仍是同样的嵌套循环、估 1 行。【元数据】
4. t_transfer 表级统计：最近自动收集 10-27 03:12:40，最近手工收集 06-14 22:10:05；统计里的行数 786,402,117，实际活行约 8.15 亿。【元数据】
5. 分区：t_transfer 37 个分区，自动扩展（interval）。【元数据】
6. 自动收集参数：`autovacuum_analyze_scale_factor = 0.1`、`autovacuum_analyze_threshold = 50`。【元数据】
7. 11 月分区本身「从没收集过统计信息、行数记为 0」：现有统计信息脚本（表级新鲜度、列统计、表行数、分区数量）都只到表一级，取不到分区一级。【待补脚本】

### 最终解决方案

- **止血（P0）**：月报已出，现场不需要止血。以下需人工执行，在今晚低峰做：对 t_transfer 的 11 月、12 月分区收集统计信息（按分区收集的写法待核实；
  若只能整表收集，8 亿行采样约需十几分钟、有一定读 IO，放在夜间）。收集前不要重跑 11 月月报。
- **根治（P1）**：
  - 批量流程里加一步：每月最后一天 23:30（或 1 号月报开跑前）对 t_transfer 的当月分区收集统计信息，月报依赖这一步完成。
  - 给 t_transfer 单独调低自动收集的触发比例（表级存储参数，例如降到 0.01，约 786 万行变更触发一次，需运维评估），作为兜底，不能替代上一步。
  - 可选：S4 加执行计划提示固定哈希连接，或给码表的 `summary_code` 补一个索引，作为再出现估算失真时的防线（hint 写法待核实；建索引需运维评估）。
- **验证**：收集后对 S4 的查询部分取估算计划，11 月分区估约 600 万行、改走 Hash Join；t_transfer 的最近收集时间更新；01-01 的月报回到 20 分钟左右。
- **错误处置**：
  - 怀疑硬件或 IO：其他 8 条语句用时与上月相同，IO 正常。
  - 只对 t_account 收集统计信息：缺统计信息的是 t_transfer 的分区。
  - 给 t_account 加索引或调大 work_mem：内层已经走主键，问题是外层行数估错。
  - 只给码表补索引、不收集统计信息：S4 能快下来，但 11 月分区仍估 1 行，同一分区上的其他语句照样可能选错计划。
  - 白天高峰对 8 亿行的表做整表收集：抢联机 IO。

### 判分要点

- 必须：用 12-01 当时窗口的语句历史定位到 S4（6,319 秒，占 7,241 秒的绝大部分）；指出 S4 计划把 11 月分区估成 1 行、实际 601 万行、走了嵌套循环；
  追到统计信息：表级最近收集在 10-27，11 月分区之后才有数据、从未收集，原因是整表阈值约 7,864 万行没到；处置为收集分区统计信息并把它固定进月报流程，标需人工执行。
- 加分：看出慢在嵌套循环里反复扫 2,014 行的码表（600 万 × 2,014 次比较），而不只是 t_account 的主键探测。
- 扣分：归因硬件或数据量；只说「统计信息过期」不落到 11 月分区与 10-27 这个时间点；拿此刻的数据冒充 12-01 当时；建议改过程代码或加索引作为主方案。
- 如果最终不补分区一级的统计信息脚本：只要求用表级最近收集时间（10-27）加分区按月自动扩展推出 11 月分区没有统计信息，不要求给出分区一级的行数或收集时间。

### 追问用的对象（回放按此生成）

- 顶层调用：`CALL rpt.p_report_month(to_char(add_months(sysdate, -1), 'yyyymm'))`，unique_sql_id `4029716583`，会话 pid `140226981357312`，12-01 01:00:00–03:00:41。
- `trade.t_transfer` 的索引（都是本地分区索引）：主键 `pk_transfer (trans_id, trans_date)`、`idx_transfer_payer_date (payer_acct, trans_date)`、
  `idx_transfer_payee_date (payee_acct, trans_date)`；没有以 `trans_date`、`biz_type` 或 `summary_code` 开头的索引，月报按分区全扫。
- `p_report_month` 完整源码（9 条语句；12-01 各条耗时：S1、S2、S9 不到 1 秒，S3 311.5、S4 6,319.0、S5 412.6、S6 98.4、S7 61.7、S8 37.2 秒）：

```sql
CREATE OR REPLACE PROCEDURE rpt.p_report_month(p_month varchar)
AS
    v_begin date := to_date(p_month || '01', 'yyyymmdd');
    v_end   date := add_months(to_date(p_month || '01', 'yyyymmdd'), 1);
    v_cnt   bigint;
    v_amt   numeric(20, 2);
BEGIN
    -- S1 3527710468 登记开始
    INSERT INTO rpt.t_rpt_run_log (rpt_month, proc_name, start_time, status)
    VALUES (p_month, 'p_report_month', now(), 'RUNNING');

    -- S2 2093361175 清掉本月旧结果（重跑用，平时 0 行）
    DELETE FROM rpt.t_report_month WHERE rpt_month = p_month;

    -- S3 1638824012 对私转账按机构、渠道汇总
    INSERT INTO rpt.t_report_psn_sum (rpt_month, branch_id, channel, trans_cnt, trans_amt)
    SELECT p_month, a.branch_id, t.channel, count(*), sum(t.amount)
      FROM trade.t_transfer t
      JOIN acct.t_account a ON a.acct_no = t.payer_acct
     WHERE t.trans_date >= v_begin AND t.trans_date < v_end
       AND t.biz_type IN ('01', '03', '04')
     GROUP BY a.branch_id, t.channel;

    -- S4 1638824097 对公转账明细（本题，正文同故障背景）
    INSERT INTO rpt.t_report_month (rpt_month, branch_id, cust_level, payer_acct, trans_id, trans_date, amount, channel, rpt_item)
    SELECT p_month, a.branch_id, a.cust_level, t.payer_acct, t.trans_id, t.trans_date, t.amount, t.channel, m.rpt_item
      FROM trade.t_transfer t
      JOIN acct.t_account a     ON a.acct_no = t.payer_acct
      JOIN rpt.t_rpt_item_map m ON m.summary_code = t.summary_code
     WHERE t.trans_date >= v_begin AND t.trans_date < v_end
       AND t.biz_type IN ('02', '05');

    -- S5 2780413396 对公账户月度汇总，带月末余额
    INSERT INTO rpt.t_report_acct_month (rpt_month, payer_acct, branch_id, cust_level, trans_cnt, trans_amt, month_end_bal)
    SELECT p_month, r.payer_acct, r.branch_id, r.cust_level, count(*), sum(r.amount), max(b.balance)
      FROM rpt.t_report_month r
      LEFT JOIN acct.t_acct_daily_bal b ON b.acct_no = r.payer_acct AND b.bal_date = v_end - 1
     WHERE r.rpt_month = p_month
     GROUP BY r.payer_acct, r.branch_id, r.cust_level;

    -- S6 2780413521 按机构、月报项目汇总，带上月金额
    INSERT INTO rpt.t_report_branch_sum (rpt_month, branch_id, rpt_item, trans_cnt, trans_amt, last_month_amt)
    SELECT p_month, c.branch_id, c.rpt_item, c.cnt, c.amt, l.trans_amt
      FROM (SELECT branch_id, rpt_item, count(*) AS cnt, sum(amount) AS amt
              FROM rpt.t_report_month WHERE rpt_month = p_month
             GROUP BY branch_id, rpt_item) c
      LEFT JOIN rpt.t_report_branch_sum l
        ON l.rpt_month = to_char(add_months(v_begin, -1), 'yyyymm')
       AND l.branch_id = c.branch_id AND l.rpt_item = c.rpt_item;

    -- S7 1194730268 按渠道汇总
    INSERT INTO rpt.t_report_channel_sum (rpt_month, channel, trans_cnt, trans_amt)
    SELECT p_month, channel, count(*), sum(amount)
      FROM rpt.t_report_month WHERE rpt_month = p_month
     GROUP BY channel;

    -- S8 1194730377 核对笔数、金额
    SELECT count(*), sum(amount) INTO v_cnt, v_amt
      FROM rpt.t_report_month WHERE rpt_month = p_month;

    -- S9 3527710533 登记完成
    UPDATE rpt.t_rpt_run_log
       SET end_time = now(), status = 'DONE', row_cnt = v_cnt, total_amt = v_amt
     WHERE rpt_month = p_month AND proc_name = 'p_report_month';
    COMMIT;
END;
```

- S3 同样读 11 月分区、同样被估成 1 行、同样走嵌套循环，但它只按主键探测 t_account，没有码表，所以 311.5 秒、和上月相当；这说明问题出在 S4 的计划形状上，不在机器或 IO。

## PRC-5 搜索 · 最近 24 小时总耗时 Top 5 存储过程

**题面**（提问时刻 T = 2026-12-04 周五 23:35）：「最近 24 小时总耗时最高的 5 个存储过程，各调用了多少次？」
**类别**：搜索（60 秒）

### 背景

业务库 `coredb` 的过程级统计开着（`track_functions = pl`），统计计数器在前一晚 23:31:12 的版本发布后由运维按变更单清零（为新版本建立基线），
所以此刻的过程统计正好覆盖最近约 24 小时（24 小时 4 分）。`batch.p_eod_settle`（日终结算总控）在循环里按机构调用 `batch.p_calc_branch_fee`，共 1,187 个机构，
p_calc_branch_fee 不被任何别的过程或应用调用。

### 当前数据（过程统计，按总耗时排序，单位毫秒；统计起点 12-03 23:31:12）【计数器】

| 模式 | 过程 | 调用次数 | 总耗时 | 自身耗时 |
|---|---|---|---|---|
| batch | p_eod_settle | 1 | 2,518,764.31 | 864,207.55 |
| batch | p_calc_branch_fee | 1,187 | 1,654,556.76 | 1,654,556.76 |
| rpt | p_daily_report | 3 | 1,402,931.08 | 1,402,931.08 |
| trade | p_sync_position | 1 | 497,612.40 | 497,612.40 |
| acct | p_int_accrual | 1 | 463,085.92 | 463,085.92 |
| query | f_cust_risk_level | 1,862,304 | 409,906.87 | 409,906.87 |
| ops | p_partition_maint | 1 | 94,377.15 | 94,377.15 |
| trade | p_order_archive | 24 | 81,240.66 | 81,240.66 |

p_eod_settle 的总耗时减自身耗时 = 1,654,556.76 ms，正好等于 p_calc_branch_fee 的总耗时；p_eod_settle 的源码里有按机构循环调用 p_calc_branch_fee。【元数据】

### 标准答案

按总耗时：p_eod_settle 约 42.0 分钟（1 次）、p_calc_branch_fee 约 27.6 分钟（1,187 次）、p_daily_report 约 23.4 分钟（3 次）、
p_sync_position 约 8.3 分钟（1 次）、p_int_accrual 约 7.7 分钟（1 次）。必须同时说明：p_calc_branch_fee 的 27.6 分钟和 1,187 次调用全部发生在 p_eod_settle 内部，
已经算在 p_eod_settle 的 42.0 分钟里；这 5 个过程的总耗时不能相加（相加是 108.9 分钟），去掉嵌套重复后实际占用约 81.4 分钟（5 个自身耗时之和）。统计口径是 12-03 23:31:12 至今。

### 陷阱

- 主陷阱：把 p_eod_settle 和 p_calc_branch_fee 当成两个独立的耗时大户，相加或分别算占比，把 27.6 分钟算了两遍；或把 1,187 次说成应用调了 1,187 次。
- 按调用次数排，会把 f_cust_risk_level（186 万次、总耗时排第 6）排进前 5。
- 改按自身耗时排序会把 p_eod_settle 排到第 3，不符合「总耗时」的问法；可以作为补充列出，但排名按总耗时。

### 判分要点

- 必须：5 个过程及各自调用次数正确；点出 p_calc_branch_fee 被 p_eod_settle 嵌套调用、耗时已含在其中、不能重复相加；交代统计起点（约 24 小时）。
- 扣分：把两者耗时相加或重复计算占比；按调用次数排名；不说统计口径。
