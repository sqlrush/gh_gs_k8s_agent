# 平台侧剧本(`platform:` 段)写法与派生规则

v1.7.0 起智能体除了白名单 SQL,还能调管控平台的 API(`api.gaussdb.*` / `api.tpops.*`,登记在
`scripts/registry/api/`)。回放后端用 `projectors/api_*.py` 回答这些调用,数据来自两处:

- **库内状态派生**(不用写):监控曲线、会话、TopSql、慢 SQL、实时会话、参数现值 / 修改历史 / 实例差异、
  主备延迟、库大小与磁盘、可恢复时间段、每晚自动备份、备份带来的主机负荷;
- **`platform:` 段**(库里推不出来的事):告警、任务中心的任务、操作日志、主机状态、库外负荷、备份策略与手工备份、
  平台巡检记录、跨区域容灾、平台 ID。

原则:**能从库内状态推出来的一律派生,不在这里写第二份。** 平台与库内是同一个世界,同一件事在两边必须对得上
(一致性检查会核,见文末)。

统一环境的默认值在 `eval/harbor/scenarios/_base/platform.yaml`:几条早已清除的历史告警、每晚 01:30 成功的自动备份
(保留 7 天)、日夜起伏的曲线(派生)、近几天零星的正常任务与操作日志、一次正常的平台日常巡检。
**健康世界里没有未清除的告警,也没有失败的任务。** 各题只写和本题有关的差异。

---

## 1. 写法总览

```yaml
platform:
  ids: {seed: core-2026, project_id: ..., instance_id: auto, instance_name: gauss-9e88}   # 一般不写
  hosts:
    - {node: dn_6003, status: [[start, normal], [T-12m, fault]]}
  alarms:
    - {name: CPU使用率过高, severity: major, node: dn_6001, first: T-48m, cleared: T-30m,
       metric: cpu_usage, threshold: 85}
  metrics:
    host_extra: [{node: dn_6001, from: T-20m, to: null, cpu_pct: 70, read_mbps: 420, write_mbps: 0}]
    disk: {capacity_gb: 4096, other_gb: 62}
  tasks:
    - {name: 修改参数模板, status: success, at: T-3h, end: T-2h58m, user: ops_admin,
       detail: {work_mem: [64MB, 4MB]}}
  operations:
    - {at: D-2 16:12:40, user: ops_admin, action: 修改自动备份策略, result: success,
       detail: {start_time: ["01:30-02:30", "09:30-10:30"]}}
  backups:
    policy: {start_time: "09:30-10:30", keep_days: 7, period: "1,2,3,4,5,6,7", differential_period: 0,
             changed_at: D-2 16:12:40, previous_start_time: "01:30-02:30"}
    nightly: true
    load: {cpu_pct: 60, read_mbps: 600}           # 备份进程的主机负荷(派生的每晚备份按它;默认 6% / 380 MB/s)
    runs: [{type: full, start: D-1 01:30, end: D-1 01:58, status: failed, reason: 归档日志不连续}]
  inspection_records:
    - {at: D0 06:00, item: 审计日志备份至OBS, result: abnormal, detail: 未开启审计日志备份至OBS。}
  dr: {peer: gauss-dr-01, type: stream, link: dn_6003, rpo_threshold_s: 60, rto_threshold_s: 600}
```

时刻写法与世界其他各节相同:`T-5m`、`T+30s`、`D-2 16:12:40`(题面日期的前两天,题面钟点那一套,即剧本帧;见 §3.4)、
`start`(很久以前)。
节点一律写世界里的节点名(`dn_6001` 主、`dn_6002` 同步备、`dn_6003` 异地异步备)。

写错在**载入时**就报 `WorldError`,写明哪一项、哪个键、收到什么,例如
`platform.alarms[0].cleared 早于 first`、`platform.backups.policy.start_time 须写成 HH:MM-HH:MM,收到 '9:30'`。
解析在 `model/platform_spec.py`。

### 合并规则(本题叠在统一环境上)

同 `world.merge`:

- `alarms`、`tasks` 的元素带 `name`,**按 name 合并**:同名项逐键覆盖,写 `remove: true` 删掉统一环境的同名项;
  要在统一环境基础上**追加**(哪怕同名)用 `alarms+:` / `tasks+:`;
- 其余列表(`operations`、`inspection_records`、`backups.runs`、`hosts`、`metrics.host_extra`)本题写了就**整体替换**,
  要保留统一环境的用 `operations+:` 这类写法追加;
- 字典(`metrics.disk`、`backups.policy`、`dr`)逐键合并。

---

## 2. 各键

### 2.1 `ids`(可选)

平台侧 ID 由世界种子确定性生成(`model/platform_ids.py`),一般不写。`seed` 换种子;`project_id` 写死 32 位十六进制;
`instance_id` 写 `auto` 或写死(32 位十六进制 + `in14`);`instance_name` 写死 `gauss-xxxx`。
世界里的三个实例在平台上是**同一个集中式实例的三个节点**(实例 ID 一个,节点 ID 三个,32 位十六进制 + `no14`)。

### 2.2 `hosts`:主机状态时间线

`[时刻, 状态]` 按先后排;状态 `normal`(默认,全程)、`fault`(宕机)、`abnormal`(主机在线、库组件异常)。

| 状态 | 节点 / 实例 | 组件(CM / ETCD / DN) | 监控曲线 |
|---|---|---|---|
| normal | ACTIVE | 正常 | 有 |
| fault | 实例 ABNORMAL | 全部 Down | 该节点该时段为空(null) |
| abnormal | 实例 ABNORMAL | 只有 DN Down(Disconnected) | 照常有 |

> 备库断开、复制延迟这类库内事实仍由库内剧本(`replication`、`instances[].down_at`,见 §4.1)决定;
> 主机状态只管平台怎么看这台主机,两边要写得一致。写了 `down_at` 而 `hosts` 没写这个节点的,平台自动从 `down_at` 起
> `fault`(`down_mode: refused` 时 `abnormal`);写了的,`down_at` 之后不能再是 `normal`(载入时报错)。

### 2.3 `alarms`:平台告警

| 键 | 说明 |
|---|---|
| `name` | 告警名(必填,合并键) |
| `severity` | `critical` / `major` / `minor` / `notice` |
| `node` | 挂在哪个节点;不写是实例级告警(节点 ID 为空串,数值按主节点的曲线) |
| `first` | 首次告警时刻(必填);之前平台上看不到 |
| `cleared` | 恢复时刻;不写 = 到此刻仍激活 |
| `status` | 不写:有 `cleared` 为 `recovered`,否则激活;写 `cleared` 表示人工清除(须同时写 `cleared` 时刻) |
| `last` | 最新告警时间的上限;不写:激活的按采集周期刷新到此刻,已恢复的取恢复前最后一个采样点 |
| `metric` | 对应的曲线(平台指标名或下表的短名);事件型告警不写 |
| `value` | 告警数值;**不写取派生曲线在 `first` 时刻(及以前最近一个采样点)的值**。写了要与曲线偏差 ≤ 5% |
| `threshold` | 阈值(写进描述) |
| `type` | `metric` / `event` / `system-metric` / `system-event` / `system`;`system` 开头的计入系统告警 |
| `category` | 告警类别;不写:指标类「性能监控」、事件类「实例状态」 |
| `description` | 描述;不写:指标告警生成「<名称>:当前值 <值><单位>,阈值 <阈值><单位>」(计数类不带单位) |
| `id` | 写死告警 ID(7 位数字串);不写按种子生成 |

写了 `value` 却没写 `metric` 报错:数值要能和一条曲线对上。想让告警数值是某个值,优先改库内剧本让曲线到那个值。

### 2.4 `metrics`

- `host_extra`:库外负荷(备份以外的作业、操作系统自身的突发)。`node`、`from`(必填)、`to`(不写到此刻)、
  `cpu_pct`、`read_mbps`、`write_mbps`。叠加在派生值上:主机 CPU 多 `cpu_pct`,读写吞吐多对应 MB/s,IO 等待随之上升。
  库内的 `env.os_runtime`(主机运行态)与之同源(§4.5);库内时间模型、会话、等待事件不受影响。
- `disk`:`capacity_gb` 数据盘容量(不写取世界 `host.disk_bytes`);`other_gb` 盘上库以外的文件(不写按容量的 1.5%)。

### 2.5 `tasks`:任务中心

| 键 | 说明 |
|---|---|
| `name` | 任务名(中文,合并键);平台上显示英文名:修改参数模板 / 应用参数模板 / 修改实例参数 → `ApplyGaussDBV5Configuration`,重启实例、主备切换、重置密码、磁盘扩容、修改实例名称、修改实例备注、添加标签、修改自动备份策略、日志推送持久化各有对应;认不出的原样给 |
| `status` | `success` / `failed` / `running` |
| `at` / `end` | 开始 / 结束;`running` 不写 `end` |
| `fail_reason` | 失败原因 |
| `user` | 操作人 |
| `detail` | 任务详情(映射) |

备份任务**不用写**:每晚自动备份与 `backups.runs` 各自生成一条(`CreateGaussDBV5AutoBackup` / `ManualBackup`)。
进行中的任务进度按已用时长 ÷ 30 分钟估,最多 95%。

### 2.6 `operations`:操作日志

`at`、`user`、`action`(中文;登录 → `loginForOpenApi`,修改自动备份策略 → `setBackupPolicy`,下载巡检报告 →
`exportInspectionReport` …)、`result`(`success` / 其他 → 告警级别 warning)、`resource`(写 `user` 表示对象是用户,
否则是本实例)、`ip`(不写按用户生成 `10.20.x.y`)、`message`、`detail`。

### 2.7 `backups`

- `policy`:`start_time` 窗口 `HH:MM-HH:MM`(**剧本帧**,东八区,与 `D0 09:30` 同一套钟点;策略接口给出时按余数换到显示帧,
  见 §3.4)、`keep_days`、`period`(ISO 周几,1 = 周一)、
  `differential_period`(差量周期,0 = 关,默认关)。**改过窗口**的题写 `changed_at` + `previous_start_time`(两项一起写):
  某晚按旧窗口算出的开始时刻早于 `changed_at` 的,那晚按旧窗口;之后按新窗口。
- `nightly`:按策略每晚自动全量备份(默认 `true`)。派生规则:
  - 开始 = 窗口起点 + 0–90 秒确定性抖动;耗时 = 库文件大小 ÷ 约 1.05 GB/s ± 6%;大小 = 库文件 × 0.38;全部成功;
  - 跑的时候主节点主机上的负荷按 `load`(默认 CPU 6%、读 380 MB/s、写 0),监控曲线与 `env.os_runtime` 上看得到;
  - 只列保留期(`keep_days`)内的,最近一次成功的全量备份始终保留。
- `runs`:剧本写的备份记录 `{type: full|diff, start, end, status: success|failed|running, reason, size_gb, auto}`。
  **某天(显示日期)写了全量 `runs` 的,那天不再派生每晚备份**(手工补的备份顶掉当晚的自动备份)。
  `auto` 默认 `true`;手工备份写 `auto: false`。`runs` 默认不加主机负荷;写 `load: true` 按 `backups.load`,
  写 `load: {cpu_pct, read_mbps, write_mbps}` 另给(没写的项按默认值);进行中(没写 `end`)的从开始一直算到此刻。
- `load`:`{cpu_pct, read_mbps, write_mbps}`,备份进程在主节点主机上的负荷(INS-05 这类「同一套全量备份很吃 CPU」的题
  写一次,每晚派生的与当天手工补的前后一致,不必再写 `host_extra`)。不写 = 现状(6% / 380 MB/s / 0)。

### 2.8 `inspection_records`:平台巡检

`at`、`item`(巡检项名)、`result`(`normal` / `abnormal` / `failed`)、`task`(任务名,默认 `daily`)、`detail`。
**同一 `at`、同一 `task` 的条目是同一次巡检**;每次巡检把全部 17 个巡检项都跑一遍:

- 有派生规则的按巡检时刻的平台曲线与状态判(CPU 用户态 ≥ 70%、内存 ≥ 90%、磁盘 ≥ 80%、连接数使用率 ≥ 80%、
  动态内存 ≥ 90%、主备延迟 ≥ 1024 MB、最长事务 ≥ 1 小时、等锁会话 ≥ 10、命中率 < 90%、近 24 小时有失败的全量备份、
  节点状态异常 → abnormal);
- 剧本点名的项以剧本为准;不在常量表里的项追加在后面(类别「诊断优化」)。
  常量表:CPU使用率、内存使用率、磁盘使用率、磁盘IO时延、实例状态、连接数使用率、动态内存使用率、主备复制状态、
  长事务、锁等待、缓冲区命中率、死锁、慢SQL、统计信息、备份状态、归档状态、审计日志备份至OBS。

巡检约 40 秒跑完,跑完之前平台上看不到这次记录。

### 2.9 `dr`:跨区域容灾(可选)

`peer` 对端实例名、`type`(`stream`)、`link` 容灾链路的源节点、`rpo_threshold_s`、`rto_threshold_s`。
不写 = 没有容灾:关系列表为空,容灾监控回 400 `DBS.280638`「容灾关系记录不存在。」(有意为之)。
写了:RPO / RTO 取源节点的 FORDR 指标(由该节点的复制落后派生),源节点宕机时状态 `archive_fail`。

---

## 3. 派生规则(不写,自动有)

| 平台上看到的 | 从哪来 |
|---|---|
| 主机 CPU | 库内忙核数 ÷ 核数 + 主机底噪(0.6–1.4%)+ `host_extra` + 备份负荷,封顶 100;库内忙核数 = SQL 负载的 CPU 并发 + 人群 / 明确会话 / 作业的 CPU 份额(wait mix 的 cpu 份额,明确会话活跃步骤按 0.4)+ 后台线程,与时间模型 CPU_TIME 同一口径(`aggregates.actor_cpu_cores / actor_cpu_seconds`);世界写了 `host.cpu_pct` 的整条按它 |
| 在线会话 / 连接数 | 该节点此刻库内客户端会话数(不含后台线程与 GRMP 自己) |
| 活跃会话 / 等待会话 | 库内活跃客户端会话;其中不在 CPU 上的为等待 |
| 锁、最长事务 | 锁图(不含 GRMP 自己)、事务中的客户端会话 |
| 磁盘使用率 | (全部库文件 + WAL 目录 + 其他)÷ 容量;WAL 目录 = max(wal_keep_segments × 16 MB + 2 个检查点周期的 WAL, 被扣住的 WAL + 一个段),被扣住的 WAL = max(复制槽保留量, 归档积压)(都从此刻写入位置往回数,同一段日志不重复算) |
| TPS、读写吞吐、命中率 | 库内同源计数器的增量(与 SQL 脚本看到的一致) |
| 主备延迟 | 主库当前写入位置 − 该备库回放位置(与 `health.replication` 一致),主节点为 0 |
| TopSql | 库内语句级累计计数器在时间窗两端的差(与 SQL 脚本同一批 unique_sql_id);备库没有语句计数器 |
| 慢 SQL | 库内执行历史里耗时 ≥ 阈值的记录;**平台保留 30 天**(库内 `statement_history` 保留期更短) |
| 实时会话 | 该节点此刻的客户端会话(与 `pg_stat_activity` 同一批 pid、同一组时刻) |
| 参数现值、修改历史、实例差异 | `params` + `param_changes`,按下面的 via 规则 |
| 可恢复时间段 | 保留期内最早一次成功全量备份的**结束**时刻起,到此刻减 60 秒(归档延迟);归档缺口把它切开 |
| 实例 / 节点状态、机房 | 主机状态时间线;主库与同步备在 DC01,异地异步备在 DC02 |
| 告警数值 | 写了 `value` 用它,否则取曲线在 `first` 时刻的值 |

### 3.1 参数的 via 规则

`param_changes` 的每条可写 `via`:

- `via: platform`:在平台上改参数模板并应用 → 进**修改历史**,平台值与实例值一起变;
- `via: sql`:绕过平台(ALTER SYSTEM、改配置文件)→ 只改实例值,出现在**实例参数差异**里;
- 不写:实例级、不限定实例的按 `platform`;写了 `instance:`(只改某一台)的按 `sql`;
- 库级 / 账号级覆盖(`scope: database / role`)不归参数模板管,两边都不出现。

内存类参数在平台上写成 `64MB`、`16GB`(整除才换,否则 `kB`)。

### 3.2 库内能力的钩子

平台侧派生从下面三个钩子取库内的复制槽与归档状况;同一张表里登记多个函数时取最大(缺口取并集)。

| 钩子 | 签名 | 影响 |
|---|---|---|
| `model/platform_disk.WAL_RETENTION` | `fn(State, t) -> bytes` | 复制槽滞留的 WAL → 磁盘使用率 |
| `model/platform_disk.ARCHIVE_BACKLOG` | `fn(State, t) -> bytes` | 未归档积压的 WAL → 磁盘使用率 |
| `model/platform_backup.ARCHIVE_GAPS` | `fn(State) -> [(起, 止或 None)]` | 归档缺口 → 可恢复时间段被切开:缺口开始后、缺口之后第一次成功全量备份结束前不可恢复 |

现在各登记了一个:`WAL_RETENTION` ← `health_repl.slot_retained_bytes`(复制槽,只在主库);`ARCHIVE_BACKLOG` ←
`archive.backlog_bytes`(`archive.failing_from` 以来没归档的日志,只在主库);`ARCHIVE_GAPS` ← `archive.permanent_gaps`
(`archive.force_recycle_at` 写了才有:日志被强制回收的那段)。另外归档失败期间可恢复时间段的终点不晚于「已归档的日志写到的
那一刻」(`archive.restorable_until`),不需要缺口也能体现「止于 T-27h」。统一环境里两个物理槽跟着备库走,保留量就是
复制落后(几百 KB),远小于 wal_keep_segments,WAL 目录还是前一项。

### 3.3 监控曲线

- 采样点落在绝对时刻的整倍数上,只给不晚于此刻的点;请求时间窗 ≤ 1 小时按 10 秒间隔,≤ 6 小时 60 秒,更长 300 秒;
  每个指标的步长 = max(采集周期, 间隔);
- 响应形态 A:每个指标一条,`node_id` 是所查节点 ID 用逗号拼接(主节点在前),`series` 以节点数据 IP 为键;
- 平台指标名见 `model/platform_metric_table.py`(133 个,11 组)。剧本(告警的 `metric`)可用短名:

| 短名 | 平台指标 |
|---|---|
| `cpu_usage` / `host_cpu_usage` | `sys001_cpu_usage` |
| `mem_usage` | `sys010_mem_usage` |
| `disk_usage` | `sys065_disk_usage` |
| `disk_read` | `sys072_disk_read_throughput` |
| `connections` / `online_sessions` | `rds143_gaussv5_online_session` |
| `connection_usage` | `rds144_online_ratio` |
| `active_sessions` | `rds117_gaussv5_active_session` |
| `wait_sessions` | `rds118_gaussv5_wait_session` |
| `lock_sessions` | `rds195_gaussv5_locks_session` |
| `long_transaction` | `rds190_long_running_transaction_exectime` |
| `dynamic_memory_usage` | `rds114_dynamic_used_memory_usage` |
| `standby_delay` | `rds083_gaussv5_standby_delay` |
| `tps` | `rds400_gaussv5_total_counter` |
| `qps` | `rds402_gaussv5_ddl_dml_dcl_count` |
| `resp_avg` | `rds096_gaussv5_resp_avg` |

### 3.4 平台返回里的时间写法

照两份 API 参考的响应示例(`model/platform_time.py`):毫秒时间戳(告警、监控、可恢复时间段、TPOPS 慢 SQL 详情、
巡检、实时会话、TPOPS 任务);带 Z 的 UTC 串(容灾记录、操作日志、TopSql 带毫秒);带 `+0800` 的串(备份、主机、
GaussDB 任务、参数修改历史);`yyyy-MM-dd HH:mm:ss +0000`(GaussDB 慢 SQL 详情);无时区串一律按 UTC。

**平台给的是真实绝对时刻,不是显示钟点。** mock 默认把显示钟点对齐题面钟点:显示钟点 = 真实时刻 + Δ
(`SceneClock.display_offset`,锚点文件的 `display_offset_s`)。平台时间一律写真实时刻(真实 epoch = 显示 epoch − Δ;
`+0800` 串写真实时刻的东八区钟点);请求里的时间参数是真实时刻,加回 Δ 再换场景时刻。产品按登录时测的库钟偏移
(库钟 − UTC = +8 小时 + Δ)把平台时间换成库钟,正好落在库内同一时刻。剧本里的时刻照旧按场景时刻写,不用管 Δ。
告警描述等文字里的钟点不换 —— 生产里库钟与平台钟点相同,这类文字产品不换算。一致性检查按产品口径换算平台时间(`check_clock.RealTime`),
不用 `platform_time`;单测在 Δ = −27900 / +900 的时钟下各核一遍(`test_grmp_replay_platform_time_units.py`、
`test_grmp_replay_platform_check_units.py`、`test_grmp_replay_platform_mgmt_e2e_units.py`)。

**剧本帧与显示帧(挂钟写法)。** Δ 按 15 分钟取整(与产品的 db_offset 取整一致,不动),所以显示的 T 与题面钟点差一个余数
`frame_shift` = 显示 T − 题面钟点(默认钟点下 ±7.5 分钟以内;`--scene-clock real` 时可达数小时)。世界里一切挂钟写法
统一按**剧本帧**(题面钟点那一套,与 `T-20m` 这类相对写法同一框架)理解,对外按余数换到显示帧:

| 挂钟写法 | 怎么处理 |
|---|---|
| `D0 09:30` 这类时刻(backups.runs、host_extra、告警、操作日志、任务…) | 本来就按剧本帧换场景时刻,显示时自然平移余数 |
| 派生的每晚备份 | 按剧本帧的日子与窗口起点起跑(`platform_time.day_start / clock_at / story_local`),与写明的 `D0` 时刻同帧 |
| 策略窗口 `start_time`、操作日志 / 任务 `detail` 里写成 `HH:MM-HH:MM` 的窗口 | 对外按余数换到显示帧,**精确到分、向下取整**(`shown_window / shown_detail`):剧本帧窗口起点之后起跑的备份,换过去仍落在窗口里 |
| 告警描述、巡检结果等文字里的钟点 | 不换 |

代价:对外的窗口与剧本里写的字面不同(余数 6 分 24 秒时 `09:30-10:30` 显示成 `09:23-10:23`);窗口精确到分,备份起跑可能
比显示的窗口起点晚不到 1 分钟 + 抖动。一致性检查核「自动备份(派生的与写明的 auto 备份)的开始时刻换回库钟,落在当时生效
的策略窗口里」(`check_api_facts.backup_windows`;策略改过的,改之前的按旧窗口)。

### 3.5 与管控适配层(`common/mgmt`)对齐的几处形状

文档前后不一、或没写单位的几处,按下表定为一种,mock 只给这一种;适配层按这里读。依据都在 `~/hw-api-catalog`
(catalog.yaml 与几份 API 参考的正文、响应示例),「以示例为准」指字段表与示例矛盾时照示例。

| 项 | 定为 | 依据 |
|---|---|---|
| 告警 `first_alarm_time` / `last_alarm_time` | **13 位毫秒整数**(不包对象,不用 ISO 串) | 告警结果列表字段表写 Object,三个 TPOPS 版本的响应示例都是 `1698079853000`,以示例为准 |
| 实例节点 IP | `nodes[].data_ip`(数据 IP,GRMP 的 dataIp 就是它)与 `nodes[].private_ip`(业务 IP,本世界与数据 IP 相同)都给;TPOPS 另给 `hostname`。实例级 `private_ips` 是**一个**元素 `"ip1 / ip2 / ip3"`(主节点在前),两个平台都这样 | GaussDB v3.3 实例列表表 4-59 nodes、TPOPS 表 4-778 NodeResult;两份响应示例的 `private_ips` |
| `configuration_id` | 实例数据里**没有**:两个平台实例列表的字段表与示例都没有,只出现在创建实例、恢复到新实例的响应里。本实例用的参数模板走参数模板列表 `config.templates`(自定义模板名 `<实例名>-params`,`user_defined: true`)与模板应用记录 `config.applied_history`(`instance_id`、`apply_result: SUCCESS`、`applied_at`) | GaussDB API 参考 §4.3.4、§4.4.13 |
| TopSql 的 `offset` | **页码,从 1 起**;0 回参数错误 | TPOPS §4.5.13:请求示例 `"offset": 1`,响应 `offset`「当前页码」、`total_page`「总页码」 |
| 计划绑定的 `offset` | **页序号,从 0 起**(0 = 第一页);`page_size` 1–100 | GaussDB §4.12.1:「SQL执行计划起始页码,取值范围:大于等于0的整数」,请求示例 `"offset": 0` |
| 可恢复时间段 | 两个平台都是**真 UNIX 毫秒时间戳**(绝对时刻,不另加 8 小时)。GaussDB 字段说明写「时区是UTC+8」、TPOPS 写「UTC」,说的是同一时刻怎么读;`date` 是 UTC 日期,时间段截到当天 `[00:00, 24:00)` UTC 且不晚于此刻,所以相邻两天的段在 UTC 零点(库钟 08:00)首尾相接 | 字段表 Long、「UNIX时间戳格式,单位是毫秒」;是否按日截断文档示例看不出(示例的时间段与所查日期对不上),截断是假设 |
| 容灾 `rpo` / `rto` | **整数秒**,写成字符串(`"0"`、`"12"`);`rpo_threshold` / `rto_threshold` 同,取剧本的 `rpo_threshold_s` / `rto_threshold_s` | 字段表 String 未写单位;两份示例 `rpo_threshold: "10"`、`rto_threshold: "900"`,只有按秒才说得通 |
| 主机内存 `spec.mem` | **GB 整数**;`vcpus` 核数整数,`root_disk_size` / `data_disk_size` 也是 GB 整数 | 字段表 String 未写单位;三个 TPOPS 版本的示例都是 `vcpus: 8, mem: 64, data_disk_size: 300`(内存核比 8) |

端到端单测 `agent/tests/test_grmp_replay_platform_mgmt_e2e_units.py` 用回放后端起取数器,让适配层的 23 个高层函数在
统一环境(另加一组带告警、参数改动、容灾的世界)里各调一次,G 优先与只开 TPOPS 各一遍,核 status、行数、时刻换成库钟
(与平台原始响应同一时刻)、无敏感字段。适配层原先与上表对不上的两处(记过 strict xfail)已改,现为普通用例:

- `plan_bindings` 原传 `offset=1`(会跳过第一页),现按上表传 0;
- `hosts` 原只按节点 id / 节点名 / 主机名对主机(GaussDB 实例列表的节点没有 `hostname`,G 优先时一台也对不上),
  现先按主机列表文档自带的 `instance_id`、`node_id`、`ip.data_ip`(mock 都给了)对,都没对上才按主机名对。

---

## 4. 库内新能力(v1.7.0)

写在世界剧本的库内各节(与 `platform:` 并列),载入时整节校验(`world._check_db`),写错报 `WorldError` 并写明哪一项、
哪个键。效果都从库内模型派生到平台侧,平台侧不用再写第二份。单测:`tests/test_grmp_replay_inworld_units.py`、
`tests/test_grmp_replay_newsql_units.py`。

### 4.1 备库不可达:`instances[].down_at`(INS-07)

```yaml
instances:
  - {name: db-standby1, down_at: T-5m}             # down_mode: timeout(默认,主机宕机)/ refused(主机在、库进程没了)
```

- 只能写在备库上(主库不可达时整个世界无从回放)。
- 从 `down_at` 起经 GRMP 连这台:HTTP 400,JDBC 原文 `SQL execution failed via JDBC on instance dn_6002: The connection
  attempt failed.`(timeout,开着耗时模拟时要等满 10 秒连接超时);refused 立即回 `Connection to <ip>:<port> refused. …`。
  外壳、HTTP 码、连接超时秒数待核实(`backend.UNREACHABLE`)。
- 复制视图:`down_at` 起这台备库的复制状态自动为 down(`replication.standbys.<节点>.states` 里加一个 down,之后不能再写回
  Streaming):主库 `health.replication` 里没有它,`synchronous_standby_names` 只列了它时剩下的备库仍是 Async;
  跟着它的物理槽变成不活跃,restart_lsn 停在断开那一刻。
- 平台侧:主机 fault(或 abnormal)、组件 Down、该节点监控为空、主备延迟停在断开时的位置。告警(「节点故障」)照常写在
  `platform.alarms`。
- **同步等待**:同步备掉线后主库写事务卡在提交上,剧本里要同时写 §4.4 的 `quiesce writes` 与一群等同步的会话,例如
  `crowds: [{id: sync_waiters, app: trade-svc, on_pool: trade-svc, count: [[T-5m, 0], [T-4m50s, 180]],
  sql: [{id: 1021684732, weight: 1}], wait: {event: wait wal sync}}]`(借连接池的人群受该池连接数封顶,要多就在
  `apps.<应用>.conns` 里加)。

### 4.2 复制槽积压:`replication_slots`(INS-02 / INS-09)

```yaml
replication_slots:                                  # 顶层写法;与 replication.slots 同一写法,合在一起,不能重名
  - {name: cdc_slot, type: logical, database: coredb, inactive_since: T-5d}
```

- 逻辑槽 `inactive_since` 之后不活跃,restart_lsn 停在那一刻消费端的位置(可写 `restart_lsn` 指定),`catalog_xmin` 可写
  (挡系统表回收,vacuum 家族用)。其余键见 `model/health_repl.py`。
- 保留量 = 此刻写入位置 − restart_lsn,即停住以来 WAL 生成量的积分(`replication.wal_bytes_per_s` × 昼夜系数,统一环境
  白天约 1.83 MB/s、夜里 ×0.14);与 `health.wal_slots.lag_bytes`、平台指标 `rds192_replication_slot_wal_log_size`、
  数据盘 WAL 目录(磁盘使用率曲线、`volume_usage`)同源。写满天数用 `platform.metrics.disk.capacity_gb / other_gb` 调。

### 4.3 归档失败:`archive`(INS-08)

```yaml
archive:
  failing_from: T-27h          # 必填:从此归档命令一直失败
  reason: 归档目标空间不足       # 平台巡检「归档状态」结果里的原因
  until: null                  # 可选:恢复时刻;恢复后按 256 MB/s 追平积压(待核实)
  retry_s: 60                  # 可选:每轮连试 3 次失败后等这么久(默认 60 秒)
  force_recycle_at: null       # 可选:日志因归档跟不上被强制回收的时刻(之后 force_recycle_warn 为真,恢复时间段永久缺口)
```

- 归档位置停在 `failing_from` 那一刻所在段的起点;未归档的积压随 WAL 生成增长,计入 WAL 目录(磁盘曲线上涨)。
- 失败次数每轮 +3、只增不减,最后失败时刻不晚于此刻,最后失败的日志是归档位置所在段(平台巡检「归档状态」不通过,
  结果写次数、日志名、最后成功时刻与 `reason`)。
- 每晚自动全量备份在失败期间结束的,失败,原因「归档日志不连续」;可恢复时间段止于已归档日志写到的那一刻(约
  `failing_from`),这之后到此刻是缺口。平台「备份失败」告警照常写在 `platform.alarms`。
- 库内:`health.archive_status` 的 `archive_lsn` / `lag_bytes` 与上面同源;写了 `force_recycle_at` 的,之后
  `force_recycle_warn = 1`。

### 4.4 写事务卡住:`quiesce` 的 `writes` / `apps`(INS-07)

```yaml
quiesce:
  - {writes: true, from: T-5m}                      # 只停写事务里的语句(读照常);until 不写 = 一直停
  - {apps: [order-svc], from: T-5m}                 # 停这些应用的全部语句(连接池整个卡住)
```

- 每项要写 `from`,以及 `tables` / `writes` / `apps` 至少一样;同写时要都满足。
- 写事务里的语句:kind 为 insert / update / delete / ddl,或任一分段写了 `wal_bytes`、`wal_ms`、`sync_ms`、`tup_*`
  (统一环境的 COMMIT 1021684732 带 `sync_ms`,算写事务的提交)。只读事务的 COMMIT 要单独写一条(不带这几项),它不受影响。
- 停跑的语句不再有执行完成:库级提交(`xact_commit`)不再增长;平台 TPS = 提交增量 + 回滚增量(`counters.rollback_per_s`),
  与库内 `health.live_counters` 两次之差同源。统一环境按上面写完卡住后 TPS 约 0.45/s;告警值要别的数,就写只读 COMMIT
  的速率或回滚速率,不要直接改告警 `value`。卡住的请求由剧本里的人群代表(§4.1)。

### 4.5 主机运行态带上库外负荷(INS-05)

`platform.metrics.host_extra`(§2.4)与派生的每晚自动备份负荷记进 `env.os_runtime`:BUSY / SYS 多 `cpu_pct` ÷ 100 × 核数
(3 成算系统态),IOWAIT 按读写吞吐折算(每 MB/s 0.005 个百分点,待核实),VM_PAGE_IN / OUT_BYTES 加上库外读写,LOAD 加上
库外占的核数。计数只增不减。不影响库内时间模型(`waitevent.instance_time`、`health.overview` 的库内 CPU 照旧)。

### 4.6 v1.7.0 新增的 4 条 SQL

| 脚本 | 来源 |
|---|---|
| `diag.asp_wait_series` | 落表 gs_asp 样本(`model/history_asp.minute_groups`,与 `diag.asp_app_series` 同一批样本、同一批会话)按分钟 × 等待事件:等锁记锁类型(relation / transactionid / tuple …),轻量锁 / IO 记事件名,STATUS 类记状态名(如 `wait wal sync`),在 CPU 上记 `none`;备库读到主库的 |
| `diag.asp_sql_series` | 同上按分钟 × 语句;只取时段内采样最多的前 `top` 条,某分钟一条都没采到给 `sql_id = 0` 的一行;`query_sample` 是归一后正文前 80 字 |
| `diag.stmt_hist_series` | statement_history 按开始时刻的分钟归桶;`slow_cnt` 按 `log_min_duration_statement`;备库回 400(同其余读 statement_history 的脚本) |
| `health.archive_status` | `model/archive.status`;分片名写 `dn_6001_6002_6003`(待核实);备库按恢复中报错、归档没开时没有行(都待核实) |

剧本不用为它们写任何东西:CPU 冲高、锁风暴照常写 `sqls` 分段 / 人群,分钟走势自然跟着变。

---

## 5. 已认可的假设

lead 已认可,联调前按此回放(标「待核实」的以现场为准):

- 主机宕机状态叫 `fault`(`platform.hosts`;`abnormal` 是主机在线、库组件异常)。
- 差量备份默认关闭(`backups.policy.differential_period: 0`)。
- 备份窗口 `start_time` 按**东八区钟点**理解(数据库时钟的钟点)。回放里写在剧本帧(与 `D0` 时刻同帧),对外给的字符串与
  派生备份的起跑都换到显示帧(§3.4「剧本帧与显示帧」);生产里两帧重合。
- 实例在 T 前 180 天创建;容灾在 T 前约 37 天搭建。
- Region 用常量。
- 平台节点名照文档风格:GaussDB 接口 `<实例名>_gaussdbv5dn<序号>_0`(主节点 dn1,其余按世界里的顺序 dn2、dn3),
  TPOPS 接口 `<实例名>_root_<序号-1>`(与该节点 hostname 相同);库内仍是 dn_6001 这一套,适配层按数据 IP 对节点(待核实:
  现场节点名的写法)。

---

## 6. 写剧本时的注意

- **gates / reference / oracle 里别写死会被余数平移的具体钟点**(备份开始 09:30:12、告警 09:32:10、窗口 09:30-10:30 …):
  mock 默认的显示钟点与题面钟点差一个取整余数(±7.5 分钟以内),这些钟点显示出来都平移了余数。要核时刻用 `{{T…}}`
  占位(按锚点渲染成显示钟点),或写宽松的正则(如 `09:[23]\d`、只核「业务时段」「两天前」这类说法)。

- 平台返回里**不得出现** mock、test、剧本、题号、场景名这类字样,也不得有敏感字段(`download_url`、口令、令牌、密钥、
  证书一类,`common/grmp/api_entry.SENSITIVE_KEY`)。告警描述、任务详情、操作日志的文字照现场口吻写。
- 平台与库内要讲同一个故事:告警首次时刻对得上曲线的拐点,`hosts` 的宕机时段对得上库内的断开,
  手工备份失败的原因对得上库内的归档情况。
- 健康世界不留未清除的告警、失败的任务;要让平台「有事」就写在本题里。
- 下面这些接口在本世界里**只能给空或固定的正常值**(现场正常状态就是这样,或世界里没有相关事实):
  SQL Patch、计划绑定、SQL 限流任务 / 模板、WDR / ASP 报告结果、资源池 / Cgroup、FFIC 文件、Dorado 存储池、
  实例标签、插件、日志推送持久化(未开启)、租户(集中式实例没有租户,`tenant.config` 回 400)、差量备份(默认关闭)、
  恢复详情(没有恢复任务,回 404)、WDR 下载(查不到任务,回 404)。

---

## 7. 一致性检查

```
cd agent && python3 -m grmp_middleware.grmp_mock.replay.check --world ../eval/harbor/scenarios/LCK-3 \
    --base ../eval/harbor/scenarios/_base            # --scripts 'api.*' 只跑管控 API
```

在 T、T+90s、T+300s 把每个管控 API 跑一遍(取值见 `check_params.api_params`),核对(`check_api.py`、
`check_api_facts.py`):不抛异常、取值过得了登记、平台报错只有登记的几种有意报错;没有敏感字段与禁用字样;
时刻不晚于此刻;连哪台实例响应都一样;实例 IP 与角色、会话数与会话时刻、SQL 编号与慢 SQL 次数、参数现值与修改时刻、
复制延迟、曲线采样点、告警数值(≤ 5%)、可恢复时间段与备份记录,都与库内同一事实一致。发现的实例一栏写「平台」。
