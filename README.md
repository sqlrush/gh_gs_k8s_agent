# gh_gs_k8s_agent

GaussDB 数据库智能体的**后端**：把 opencode 与 GaussDB / openGauss 诊断技能放进 Kubernetes。
每个用户一个隔离的环境（按需建 Pod，或固定池化的槽位），状态全部在 NAS 上；接入网关负责认身份、分配环境、反向代理。

本仓库是**联合项目**：我方负责后端，前端方负责前端，双方（含各自的编码智能体）在同一个仓库里协作。

## v1.7.9 · 2026-12-28

[修改说明与新旧结论对照](docs/delivery/v1.7.9-修改说明.md) · [安装与环境变量说明](docs/delivery/v1.7.9-安装与环境变量说明.md) · [下载 v1.7.9](https://github.com/sqlrush/gh_gs_k8s_agent/releases/tag/agent-v1.7.9)

巡检返回的那一行结论写明所问时刻的读数、具体对象和处置，不再是「需复核……部分信息待核实」：

| 典型场景 | v1.7.8 返回的一行结论 | v1.7.9 返回的一行结论 |
| --- | --- | --- |
| **锁阻塞**（P0） | P0｜告警已确认，空闲事务持锁阻塞后续请求。请立即核对持锁会话及事务起点，联系业务方确认提交或回滚。 | P0｜**09:45 活跃会话告警属实**；初步判断：**report-svc 会话 140213876543232 空闲事务持锁 2427 秒，阻塞 161 个会话**。请立即与 report-svc 负责人确认会话的业务结果，再提交或回滚其事务。 |
| **主机备份拉高 CPU**（告警与库内口径不一致） | P2｜告警指标口径不一致，仍需复核CPU 负载，部分信息待核实。请比对主机 CPU 曲线和同一时段的高耗时 SQL。 | P2｜**09:29 主机 CPU 告警指标口径不一致（主机 96.4%，库内仅 32.5%）**；**主机 CPU 的抬升来自自动备份（库外负荷），不是数据库业务**。请核对备份窗口和进度，与运维确认能否避开业务高峰或限速。 |
| **参数改小导致落盘** | P2｜需复核排序参数变化与临时文件溢出的关系，另有3项同级发现。请核对参数变更前后的溢出量、耗时和并发内存预算。 | P2｜**参数 work_mem 由 64MB 改为 4MB，语句 3058812746 临时文件溢出 55.6 GB**；另有6项同级发现。请与变更负责人确认 work_mem 的改动是否符合预期，评估影响后经审批决定是否改回 64MB。 |

全部 7 组对照见[修改说明](docs/delivery/v1.7.9-修改说明.md)。应用名和编号来自测试场景，参数变更一句由修正后的代码用同一次巡检的取数重新生成。

巡检按原话里写明的业务库登录，与诊断镜像一致，不再一律登录 `postgres`，巡检账号需要有这些库的连接权限。从 v1.7.6 或 v1.7.8 升级沿用 184 条 SQL 和 104 条管控 API，返回格式和必填配置没有变化。

## v1.7.8 · 2026-12-27

[修改说明](docs/delivery/v1.7.8-修改说明.md) · [安装与环境变量说明](docs/delivery/v1.7.8-安装与环境变量说明.md) · [下载 v1.7.8](https://github.com/sqlrush/gh_gs_k8s_agent/releases/tag/agent-v1.7.8)

首诊命令自带登录并当场执行只读必查。个别地方没过核对时只去掉那一部分，已查实的读数、对象和结论照常写出。生产变更写齐执行人、审批、风险、回退和复验。巡检报告正文开头先交代依据和对象，到时限按已取得的数据交兜底报告。Fuyao 模板镜像不再带构建时生成的 SSH 主机密钥，两种模板要重新注册。

同一套 58 道验收题、同一判定标准下，程序检查通过率由 v1.7.6 的 86.2% 升到 96.6%，严格通过率由 27.6% 升到 47.0%。有 6 道题的匿名对比分低于 v1.7.6，故障诊断类仍然最弱，详见修改说明。

从 v1.7.6 升级沿用 184 条 SQL 和 104 条管控 API，接口和必填配置没有变化。v1.7.7 没有单独对外发布，它的改动都包含在本版里。

## v1.7.6 · 2026-12-25

[交付手册与接口示例](docs/delivery/v1.7.6-交付手册.md) · [在线手册与 58 题台账](https://sqlrush.github.io/gh_gs_k8s_agent/delivery-v1.7.6/)

巡检结果在 NAS 保留完整分析，前端通过 4097 读取一至两句总结和完整状态行。沿用 v1.7.5-r1 的无 rg 技能加载插件。升级前请核对归档积压、镜像清单和调用方兼容性。

第 12、13 轮共完成 106 次实测，复测范围为第 11 轮未通过的 17 题。58 题滚动统计中，程序通过 50 题，最终通过 41 题。程序、最终通过数和双裁判盲测一致性均未达目标。

[下载 v1.7.6](https://github.com/sqlrush/gh_gs_k8s_agent/releases/tag/agent-v1.7.6) · [巡检包与归档组件](https://github.com/sqlrush/gh_gs_k8s_agent/tree/inspect-v1.7.6)。独立巡检包新增 `archiver/`，自建镜像须同时更新归档进程和网关，业务后端只从 4097 读取结果。

## v1.7.5 · 2026-12-23

[交付手册和 58 题实测分析](https://sqlrush.github.io/gh_gs_k8s_agent/delivery-v1.7.5/)　·　[下载镜像包](https://github.com/sqlrush/gh_gs_k8s_agent/releases/tag/agent-v1.7.5)　·　[升级和回退](docs/delivery/v1.7.5-安装与环境变量说明.md)　·　[改动清单](docs/delivery/v1.7.4-v1.7.5-代码差异.md)

本版主诊加载技能无需安装 rg。知识库文档与图谱共用检索词，诊断及巡检加强对时间、对象和实测数据的核对。按程序检查和至少一位裁判认可的要求，滚动验收通过 41/58 题，其中 37 题沿用历史结果，21 题复测后新增 4 题。详见[逐题记录](https://sqlrush.github.io/gh_gs_k8s_agent/delivery-v1.7.5/#cases)。

从 v1.7.4 升级保留 184 条 SQL 和 104 条管控 API，无增量登记。巡检补查默认关闭。128K 需按模型能力配置。业务知识库包单独提供，见[部署图解](https://sqlrush.github.io/gh_gs_k8s_agent/kb-prod47/)。

## 发布出口（v1.5.0 起）

**本仓库是对外发布的唯一出口。** 每个发布版本在这里同时提供下面几样，版本号一致：

| 内容 | 位置 | 标签 |
|---|---|---|
| 完整源码（构建全部镜像所需） | `main` 的 `agent/`、`docker/`、`frontend/`、`gateway/`、`k8s/`、`release/`、`scripts/`、`acceptance/`、`delivery/` | `agent-v1.7.9` |
| Fuyao 沙箱模板材料 | `main` 的 [`e2b/`](e2b/)（模板注册脚本、临时仓库、`Dockerfile.e2b`；与离线包的 `e2b/` 逐字节相同；`Dockerfile.e2b` 预装平台建模板要的系统包） | `agent-v1.7.9` |
| 对外手册与白名单 | `main` 的 [`docs/`](docs/)（白名单在 `docs/delivery/`） | `agent-v1.7.9` |
| 诊断技能包 / 知识库导入技能包 / 巡检技能包 | 分支 `diag` / `kbimport` / `inspect`（见下表） | `diag-v1.7.9` / `kbimport-v1.7.9` / `inspect-v1.7.9` |
| 容器镜像与沙箱模板镜像 | `ghcr.io/sqlrush/gaussdb-agent-*:agent-v1.7.9-oc1.18.27`（见下文「Fuyao 沙箱运行模式」） | — |
| 离线交付包（全部文件：镜像、沙箱模板 OCI 包、K8s 清单与手册、发版台、`release.yaml`、校验文件） | [发布页 agent-v1.7.9](https://github.com/sqlrush/gh_gs_k8s_agent/releases/tag/agent-v1.7.9) 的附件，下载后 `shasum -a 256 -c *.sha256` 核对 | `agent-v1.7.9` |

代码在开发仓库 [gh_agent_k8s](https://github.com/sqlrush/gh_agent_k8s) 开发，每次发版整体同步到本仓库 `main` 并打同名标签；三个技能包分支（v1.7.0 起多了巡检技能包 `inspect`）由转化脚本 `delivery/transform.py` 从同一发布标签自动生成。**不要在本仓库直接改代码或这三个分支**（转化脚本发现手改会停下），改动在开发仓库做、下次发版同步过来：

| 分支 / 标签 | 内容 | 用在 |
|---|---|---|
| [`diag`](https://github.com/sqlrush/gh_gs_k8s_agent/tree/diag) / `diag-v1.7.9` | 诊断技能包：`AGENTS.md`、`common/`、21 个诊断技能（v1.7.1 起多了白名单取数 `gaussdb-whitelist`）+ `gaussdb-kb`、`scripts/registry/`（白名单脚本定义）、`whitelist/`（184 条白名单 DML、对齐 SQL `scripts-align.sql`、管控 API 登记 `scripts-api.sql`（104 条，本行 GRMP 支持管控 API 转发后整份导入一次，没导时不影响运行）、历次增量与清单；历史长事务增量见本页开头） | 自有环境中的诊断 |
| [`kbimport`](https://github.com/sqlrush/gh_gs_k8s_agent/tree/kbimport) / `kbimport-v1.7.9` | 知识库导入技能包：`AGENTS.md`、`common/`、`gaussdb-kb-import`、`gaussdb-kb-init`、`gaussdb-kb`、`rootspec/search_docs.py`、`补充说明.md` | 知识库导入环境 |
| [`inspect`](https://github.com/sqlrush/gh_gs_k8s_agent/tree/inspect) / `inspect-v1.7.9` | 巡检技能、只读根提示词、技能加载插件、白名单和 [`archiver/`](https://github.com/sqlrush/gh_gs_k8s_agent/tree/inspect-v1.7.9/archiver)。目录内含 NAS 归档进程、4097 网关和共享库，共 8 个文件。自建镜像还需接入主仓的巡检角色、[收尾插件](docker/opencode-plugins/inspect-turn.js)和[启动脚本](docker/entrypoint.sh)。 | [巡检镜像与自建接入](https://sqlrush.github.io/gh_gs_k8s_agent/delivery-v1.7.6/#s5) |

<details><summary>早期版本变更记录</summary>

v1.4.7 起诊断站在应用 DBA / 运维 DBA 的角度（指标异常追到引起它的 SQL、会话、应用、表；处置先改应用、再做运维操作，参数只在典型场景给）。v1.4.8 修复 api 模式登录：中间件按实例 IP 固定连一个库、不按库名切换，原来填业务库名一律登录不了；v1.4.9 起库名与 schema 的限制全部放开（库名核对不拦登录；同名表跨 schema 取一个照常跑），中间件固定连 postgres 时业务库的 SQL 按执行历史调优。v1.4.11 按现场切库方案调用中间件时带 `dbName`：登录时给了业务库（`--database <业务库>`），表、索引、执行计划、统计信息、存储过程就在该业务库上取，SQL 执行历史与 WDR 快照仍在 postgres；白名单要导本版增量，登录看到「已直连」即生效。v1.4.12 起现场白名单没导入该增量时也不报错（取数在 postgres 上），查不到慢存储过程时说清是没切到业务库、参数关着还是还没有调用记录。v1.4.13 是上生产前的稳定版：界面上不出现报错原文（中间件地址、接口路径、实例 ID 不显示，原文进本机诊断日志、报错带详情编号），某一项取不到时写「这一部分无法查询」、其余照常给出；不再发两段 SQL；视图没数据时换 SQL 取。v1.4.14 新增交互耗时分析：`python3 $SK/common/timing/cli.py --last 3 --html /tmp/耗时报告.html` 统计一次提问里每一步（模型等首字、思考与输出、工具中的 GRMP 与数据库、运行时空档）用了多久并写出慢在哪，纯脚本统计、不调模型；修复死元组清单与锁堵塞成对明细在 M 兼容业务库上报 un support type。v1.5.0：部署自检不再中途退出（技能目录里漏放 `scripts/` 时，白名单两项标「无法比对」并说明怎么补，其余照常检查）；4 条在业务库执行的脚本把 `||` 拼接改为 `concat`，修复 M 兼容业务库上报「argument of OR must be type boolean」；安装时 `scripts/` 与 `common/` 放同一层、设置 `GSDB_SKILLS_DIR` 列为必做项；cite-check 认官方文档集的引用；部署自检与发版台按白名单实际缺口列出要依次导入的增量；后端新增 Fuyao 沙箱运行模式（预览）与资源大盘（见下文），只装技能包的环境不受影响。v1.5.1：业务库 M 兼容——现场在 M 兼容业务库上报错的诊断脚本（分区体检、表写入计数、统计信息过期、SQL 审查的表 / 索引清单、过程模糊查找等）改成 A / M 两种兼容模式都能执行的写法；登录识别业务库兼容模式并写进登录输出，M 库上存储过程源码不走 ADM_SOURCE、语句检查与取表名按 MySQL 词法；模型按兼容模式写改写语句（根提示词加 3 行、SQL 调优与存储过程调优的技能说明各加半句、新增 M 兼容写法参考）；部署自检加 `--m-trial`，把 41 条业务库脚本各试跑一次（升级后请跑一次并把输出发回）。v1.7.3（v1.7.2 没有单独发布，改动并入本版）：**白名单 SQL 自动生成补齐闭环，诊断接入生产问题知识库与已知缺陷判定**——技能和白名单都取不到关键事实时，智能体自己写只读 SQL，经检查后连同登记语句写进回答；按现象也能检索，覆盖判定更准、申请检查加严，申请可附一条由 DBA 经审批后人工执行的处置语句（授权、推进序列、启停触发器、建或重建索引）；申请登记进白名单后，下次遇到同一缺口优先执行它、不再重复申请（要求 GRMP 命令清单返回 SQL 正文，部署后跑 `whitelist.py doctor --refresh` 确认）；本会话还没成功跑过诊断技能时，白名单的检索、执行、申请在工具层拒绝。本行提供的 47 个生产问题整理成知识库（md 条目 + 图谱，知识库包单独交付，不在本仓库与离线包里），已知缺陷按实例版本与部署形态判定，首诊后按实测补查知识库；诊断取证、证据门与写作一批通用改进，回答出口新增 7 个插件（只在镜像形态）；没指明实例时登录说明带「默认」的实例；新增可选配置 `MODEL_REASONING_EFFORT`（不设即模型服务默认档）。安全红线「不归为数据库缺陷」改成「已知缺陷」条款（知识库登记过、鉴别读数齐全才能点名，禁提热补丁），须本行安全侧确认。白名单不变（183 条），从 v1.7.1 升级不用导；网关、前端与 K8s 清单除镜像标签与 Job 名外没改。逐条说明见 [docs/delivery/v1.7.3-修改说明.md](docs/delivery/v1.7.3-修改说明.md)，与 v1.7.1 的代码差异见 [docs/delivery/v1.7.1-v1.7.3-代码差异.md](docs/delivery/v1.7.1-v1.7.3-代码差异.md)。v1.7.1：**诊断新增白名单取数与 SQL 申请**——技能的输出里缺一项会影响结论的数据时，智能体先在 GRMP 白名单里找能覆盖它的条目，按编号、填好参数执行（只执行我方判定为只读的条目，参数按登记类型校验，结果可以在本机再筛选、汇总），结果照常记进证据台账；白名单里也没有时，在回答末尾给出「建议加入白名单的 SQL」：SQL、参数、对本次排查有什么帮助，以及可直接导入的登记语句，申请同时记进报告目录。新技能 `gaussdb-whitelist`；白名单增至 183 条（`scripts-delta-20261216.sql` 新增 20 条宽口径只读条目，本行可以只导其中一部分，或直接执行 `scripts-align.sql` 一步对齐）；新开关都在 `agent-config`、都有默认值（`GSDB_WL_MODE` 等七项，`off` 即回到 v1.7.0 的行为）；巡检默认不启用。安全红线相应改写三处。逐条说明见 [docs/delivery/v1.7.1-修改说明.md](docs/delivery/v1.7.1-修改说明.md)，与 v1.7.0 的代码差异见 [docs/delivery/v1.7.0-v1.7.1-代码差异.md](docs/delivery/v1.7.0-v1.7.1-代码差异.md)。v1.7.0：**新增巡检，管控平台只读接口经 GRMP 接入**——新镜像 `gaussdb-agent-inspect`（K8s 里固定 1 副本的普通 Deployment，不进沙箱）：给一个实例（可带一条告警或一句话），不反问、自己取证给结论，结论（`report.md`、`report.json`）落到 NAS 的 `inspect/` 永久留档，本行的告警平台、运维门户、定时任务经同一个接口（端口 4097，HTTP Basic）触发；管控平台（GaussDB 管理面、TPOPS）的只读接口经 GRMP 转发接入，本版只有巡检调用，没开通的接口按「本环境未开通」处理；首诊、证据门与健康检查补强（参数变更作根因、归档进度、事务内空闲的会话写明用户等），三种部署形态都生效。白名单增至 163 条（`scripts-delta-20261211.sql` 新增 4 条、没有更新，或直接执行 `scripts-align.sql` 一步对齐），另有管控 API 登记 `scripts-api.sql` 104 条，本行 GRMP 支持管控 API 转发后再导入；新配置项都在巡检自己的 `inspect-config` 里、都有默认值；巡检只支持 K8s 容器版（技能包 `inspect-v1.7.0` 照出，但不支持在自有环境装技能包跑巡检）。部署与接口见 [docs/delivery/v1.7.0-巡检部署说明.md](docs/delivery/v1.7.0-巡检部署说明.md)，管控 API 登记见 [docs/delivery/v1.7.0-GRMP管控API登记需求.md](docs/delivery/v1.7.0-GRMP管控API登记需求.md)，与 v1.6.2 的代码差异见 [docs/delivery/v1.6.2-v1.7.0-代码差异.md](docs/delivery/v1.6.2-v1.7.0-代码差异.md)。v1.6.2：**时间一律按数据库的钟点，锁与阻塞、首诊的处置更贴合现场**——登录时顺带测一次数据库钟点偏移，检查时间、相对时段换算、语句已运行多久与快照新旧都按数据库钟点（不新增白名单脚本）；阻塞链根部是自动清理、排他 DDL 排队挡住业务、事务内空闲的根会话、同一作业被重复拉起这几种情形给出对得上的止血与防复发措施；首诊补统计信息失真时点名仍在读表的长语句、问 CPU / 变慢时对照语句的数据 IO 与 CPU 占比、等同步备的提交、按应用的连接构成与连接泄漏、按时段首诊的快照端点容忍；写作素材分出「待解释的现象」「已排除的库内原因」「口径说明」，证据门退回判断时附一份可照抄重交的判断模板；`diagnose.py record` 放行锁等待、WDR、执行计划、SQL 优化等诊断常用的只读技能；SQL 优化取估算计划报错时降级输出现状与趋势；鲲鹏 / Fuyao 沙箱的诊断环境启动不再等知识库。白名单不变（159 条），没有新配置项；与 v1.6.1 的代码差异见 [docs/delivery/v1.6.1-v1.6.2-代码差异.md](docs/delivery/v1.6.1-v1.6.2-代码差异.md)。v1.6.1：**按问题分类限时、证据不足以确证时给潜在根因**——分析类问题 180 秒内答完（150 秒截止取证），搜索类仍严格 60 秒；首轮发现不止一条独立线索的分析类复合题自动延长到 300 秒（260 秒截止取证），不再问用户。证据凑不齐确证条件时，按可能性给 1–3 个有本次实测依据的潜在根因并写明还差哪项证据，连实测依据都没有才答「还不能确定根因」；诊断轮到截止线仍没提交判断时，交写明已查到的事实与还缺证据的答复（runtime 镜像里的插件，只在容器版与沙箱生效）。新增 `diagnose.py record`，把 gaussdb-health、gaussdb-memanalyze、gaussdb-topsql 的实测记进证据台账；首诊补强只给时段时的快照对与分钟级拐点、复制延迟、仍在执行的 IO 大语句、问 CPU 时按 CPU 时间挑语句，以及所问时段已过去时的时段回看；修正几处报错退出、把排查引错方向或数字少算的技能输出；交付物里的旧称呼统一，清掉测试库内部代号与内部路径；镜像构建与冒烟时核对 opencode 插件能否全部加载，产品镜像不再带中间件模拟器代码与开发工具目录。没有新配置项。白名单增至 159 条（`scripts-delta-20261208.sql` 新增 4、更新 3，或直接执行 `scripts-align.sql` 一步对齐）；与 v1.6.0 的代码差异见 [docs/delivery/v1.6.0-v1.6.1-代码差异.md](docs/delivery/v1.6.0-v1.6.1-代码差异.md)。v1.6.0：**精准回答改版（确证的核心根因、有骨架不填表、知识库优先、60 秒目标与受控并行）**——新增 `gaussdb-diagnose`（主诊入口：四层环境建档、首诊包并发采集、受控子代理并行查证、五道硬校验证据门、时段对比、应急留证与复查）、`gaussdb-changes`（变更追溯：参数差异 / DDL / 统计信息）、`gaussdb-logparse`（纯本地日志解读）三个诊断技能（诊断镜像 18 → 21 个技能）；改版回答模板与提示词，去掉僵硬逐项填表格式，仅保留经实测证据确证的 1 个或多个核心根因并支持实例记忆与双层豁免；知识库检索前置并按本地规范 / 案例 / 基线优先于官方文档集及实例环境加权，支持本地受影响缺陷匹配；新增可选环境变量 `GSDB_FANOUT_MAX`（主诊并行子代理分支数上限，默认 3，`0` 关并行，注册 `gsdb-worker` 子代理）与 `GSDB_TRIAGE_CONCURRENCY`（首诊包内部并发采集线程数，默认 3，范围 1–6）；同步加固容器只读权限与模型凭据隔离。白名单增至 155 条（`scripts-delta-20261204.sql` 新增 20、更新 5，或直接执行 `scripts-align.sql` 一步对齐）；与 v1.5.9 的代码差异见 [docs/delivery/v1.5.9-v1.6.0-代码差异.md](docs/delivery/v1.5.9-v1.6.0-代码差异.md)，能力、升级步骤、逐题回归结果与已知问题的逐项对比见 [docs/delivery/v1.5.9-v1.6.0-版本对比.md](docs/delivery/v1.5.9-v1.6.0-版本对比.md)。v1.5.9：模型答完后不再因上下文压缩自动续跑、多问一句，对话页不再显示压缩摘要；问数据库版本、主备、账号这类基本信息一两步答完（登录与 `login.py --status` 直接给出）；中间件白名单没导全时，健康检查、部署自检、登录与大盘直接点名哪条脚本、属于哪份增量、怎么对齐；Windows 7 等显示不了彩色表情的浏览器上，严重度换成带颜色的文字标签；鲲鹏沙箱知识库同步的提示与超时再收尾（发布慢的根因已去掉）。白名单不变（135 条），**升级前请先跑部署自检、把中间件白名单对齐到 135 条**；与 v1.5.8 的代码差异见 [docs/delivery/v1.5.8-v1.5.9-代码差异.md](docs/delivery/v1.5.8-v1.5.9-代码差异.md)。v1.5.8：用 http 加 IP 访问时，对话框里加附件（「+」、粘贴、拖入图片）不再悄无声息地失败——浏览器只在 https / localhost 下提供附件编号要用的摘要接口与剪贴板接口，网关注入的兼容补丁把这两样补上；白名单不变（135 条）；与 v1.5.7 的代码差异见 [docs/delivery/v1.5.7-v1.5.8-代码差异.md](docs/delivery/v1.5.7-v1.5.8-代码差异.md)。v1.5.7：鲲鹏沙箱（Fuyao）下知识库导入后的同步不再中断——多位管理员交替发布时自动合并再发布（两边都改过的以本地为准、服务端那份另存，不丢改动），导入沙箱定期取回别人发布的内容；`kb.py health` 与大盘显示知识库发布 / 同步状态，新增 `kb.py sync-check`（查清导入的内容为什么在大盘看不到：出在哪一步、原因、怎么修）与立即同步等修复命令，导入环境的模型据此自己排查并动手修复；关闭 opencode 启动时后台联网安装插件依赖（能连上 npm 仓库时会让内存冲高、对话中断）；加固了沙箱里程序文件的权限。白名单不变（135 条）；已经卡住的导入沙箱升级前先按手册救出改动；与 v1.5.6 的代码差异见 [docs/delivery/v1.5.6-v1.5.7-代码差异.md](docs/delivery/v1.5.6-v1.5.7-代码差异.md)。v1.5.6：知识库导入环境新增「上传文件」入口(对话页按钮),K8s 与鲲鹏沙箱(Fuyao)两种部署都把文件直接传进导入环境的收件目录（原来鲲鹏沙箱里传了没反应：沙箱不挂 NAS，平台写进 NAS 的文件到不了沙箱）；导入环境的提示词指向这个入口，排查上传问题不再读内部配置、不整盘搜文件。WDR 里被截断的 SQL 带「…〔截断〕」并在表后列出全文，执行计划上方标明「计划性质」（现在的估算 / 当时实际执行的），内存分析的推断写明「按执行计划粗估，不是实测」（1.5.5 自动化回归没通过的两题在脚本层兜底）。白名单不变（135 条）；与 v1.5.5 的代码差异见 [docs/delivery/v1.5.5-v1.5.6-代码差异.md](docs/delivery/v1.5.5-v1.5.6-代码差异.md)。v1.5.5：回答降噪；生产环境禁查的 ASP 内存视图不再查询；内存冲高时定位到会话、SQL 与算子——同一原因的「无法查询」只说一次、全部查不了时一句话，一维出错只这一维不可用，排除口径挪到榜单末尾，环境事实不当发现，给智能体的指引单独成块不转述；审计日志查询与 COPY 不进业务榜单（审计查询耗时大时单独一句）；复制槽保留位置无效的不判风险；时段锁回看改为只读落表的 gs_asp（最近还没落表的那段写明看不到）；内存分析在 `resource_track_level = query` 下按会话拆内存上下文定位算子、事后按 SQL 的排序 / 哈希统计与执行计划推断（标「推断」），改参数不作处置；模型配上下文上限、超长报错改写后自动压缩、压缩摘要用中文；含 `>` 的 SQL 用加引号的 heredoc 交给技能脚本（不再被命令白名单拦），WDR 不写文件也能跑完。本版引入自动化回归，覆盖本版问题的 22 道题 1.5.5 通过 20 道、1.5.4 通过 6 道。白名单 135 条（增量 20261201）；提示词与工具的逐条修改见 [docs/delivery/v1.5.5-提示词与工具修改说明.md](docs/delivery/v1.5.5-提示词与工具修改说明.md)，与 v1.5.4 的代码差异见 [docs/delivery/v1.5.4-v1.5.5-代码差异.md](docs/delivery/v1.5.4-v1.5.5-代码差异.md)。v1.5.4：结论照实说、做不到的讲真实原因——SQL 调优与存储过程调优的回答开头是「结论」（建议改 / 不需要改 / 需要你补充信息），建议标明收益是实测、估算还是推断；做不到的事在各技能报告末尾「限制说明」里写清原因、要开放什么（找谁）、开放后能做到什么。经中间件时改写比较估算代价（两次 EXPLAIN，不执行），统计陈旧时先请 ANALYZE，调用存储过程 / 表函数的 SQL 改道存储过程调优；存储过程里由入参决定的动态 SQL 直接问用户；取不到源码时讲清原因。白名单对齐 SQL `scripts-align.sql`：不管导到了哪一份，第一部分整段执行、第二部分只补缺的几条，部署自检与发版台都指向它。Fuyao：两个模板镜像预装平台建模板要的系统包（不通外网也能注册），沙箱报到时自报地址、网关核实身份后使用（集群做源地址转换时也能找到），快速搭建手册给网关的网络策略放行 API Server 的真实地址；v1.5.3 之后补发的模板离线包与网关补丁 hf1 都已并入。白名单不变（133 条）；本版改了提示词（根提示词、四个技能说明、两份回答模板）。与 v1.5.3 的代码差异见 [docs/delivery/v1.5.3-v1.5.4-代码差异.md](docs/delivery/v1.5.3-v1.5.4-代码差异.md)。v1.5.3：老浏览器上的对话页与三条报错提示——Windows 7 上的 Edge 109、Chromium 108 内核的浏览器打开对话页，行内代码显示成黑块（样式用了 111 以上才认的 `color-mix()`），网关给对话页加老浏览器兼容补丁（新浏览器上不起作用，gateway-config 的 `LEGACY_COMPAT` 可关）；中间件回「调用方不存在」时提示核对 `GRMP_APPKEY`，内存分析 WLM 层只回「执行失败」时先说权限并给 DBA 验证 SQL，部署自检 `--m-trial` 标出不交付的脚本。白名单不变（133 条），提示词未改。2026-11-28 补发不通外网也能注册的沙箱模板包 `gaussdb-agent-v1.5.3-oc1.18.27-e2b-arm64-offline.oci.tar`（见《版本说明》v1.5.3「补发（2026-11-28）」）；同日网关补丁 hf1：集群对沙箱出来的连接做源地址转换时，网关拿到节点地址、找不到沙箱（发消息一直「正在准备环境」），改为地址先核实身份再用（见《版本说明》v1.5.3「网关补丁 hf1（2026-11-28）」）。与 v1.5.2 的代码差异见 [docs/delivery/v1.5.2-v1.5.3-代码差异.md](docs/delivery/v1.5.2-v1.5.3-代码差异.md)。v1.5.2：业务库 M 兼容第二轮——M 兼容业务库上中间件把布尔列取成 `[B@…`（原值丢失），健康检查报「无法识别的布尔取值」、SQL 调优与 vacuum 报错、SQL 审查把每张表判成没有主键；在业务库执行的脚本输出列全部改成 M 兼容库能原样取回的类型（布尔输出 1/0、名字类转成文字），新增 YAML 格式执行计划供 M 库上的代价推演用，布尔解析认不出就报错，部署自检 `--m-trial` 检查取回来的值（升级后请在 M 兼容业务库上跑一次并把输出发回）。提示词未改。与 v1.5.1 的代码差异见 [docs/delivery/v1.5.1-v1.5.2-代码差异.md](docs/delivery/v1.5.1-v1.5.2-代码差异.md)；与 v1.5.0 的代码差异见 [docs/delivery/v1.5.0-v1.5.1-代码差异.md](docs/delivery/v1.5.0-v1.5.1-代码差异.md)，v1.4.14 → v1.5.0 见 [docs/delivery/v1.4.14-v1.5.0-代码差异.md](docs/delivery/v1.4.14-v1.5.0-代码差异.md)。每个分支根目录的 `补充说明.md` 写着：版本对应、包内容与技能版本、依赖（Python 包与系统程序）、环境变量（必填 / 默认值）、SQL 白名单与上一版的差异、

</details>
根规范目录约定、变更摘要。

```bash
git clone -b diag-v1.7.9 https://github.com/sqlrush/gh_gs_k8s_agent.git gaussdb-diag          # 诊断技能包
git clone -b kbimport-v1.7.9 https://github.com/sqlrush/gh_gs_k8s_agent.git gaussdb-kbimport  # 知识库导入技能包
git clone -b inspect-v1.7.9 https://github.com/sqlrush/gh_gs_k8s_agent.git gaussdb-inspect     # 巡检技能与归档组件
```

**巡检自建镜像**请按[手册第 5 节](https://sqlrush.github.io/gh_gs_k8s_agent/delivery-v1.7.6/#s5)安装 `archiver/`、启动网关和归档进程并挂载 NAS。通过 4097 验收，返回的两行内容应与 NAS 报告分界线后的两行完全一致。

**以下示例仅用于诊断技能包。** 将文件安装到实际使用的技能目录，下例以 `/workspace/.opencode/skills` 为例。

```bash
SK=/workspace/.opencode/skills
cp $SK/common/config.yaml /tmp/config.yaml.bak          # 先备份本地配置(中间件地址等),包里的同名文件只是模板
cp -r gaussdb-diag/common/. $SK/common/
cp -r gaussdb-diag/scripts/. $SK/scripts/
cp -r gaussdb-diag/skills/* $SK/
cp /tmp/config.yaml.bak $SK/common/config.yaml          # 还原本地配置
cat $SK/common/VERSION                                 # v1.7.9 显示 agent-v1.7.9
```

`AGENTS.md` 放进 opencode 的配置目录。换完**新开对话**（旧对话里读进来的还是旧版技能说明）。

**两项必做**（v1.5.0 起写进补充说明）：`scripts/` 必须和 `common/` 一起放在技能目录下（上面第 3 条 `cp` 命令），部署自检要拿它和中间件登记的清单比对；启动 opencode 的环境里必须设置 `GSDB_SKILLS_DIR`（例如 `export GSDB_SKILLS_DIR=/workspace/.opencode/skills`），根提示词里的命令、部署自检与耗时统计都按它找脚本。**升级顺序**：先把白名单增量导入中间件，再换技能包。

装完后登录任一实例，在对话里说「做一次部署自检」（或运行 `python3 $SK/gaussdb-login/scripts/selfcheck.py --session <句柄>`）：它核对技能包版本、白名单是否导全、关键脚本能否执行（含执行账号权限）、数据库监控开关，以及（v1.4.11 起）本会话是否切到了业务库、行方白名单里各脚本的执行库与本版是否一致，逐项写明结论和找谁。

`main` 上的代码与发布标签 `agent-v1.7.9` 一致：`git clone -b agent-v1.7.9 https://github.com/sqlrush/gh_gs_k8s_agent.git`，按《[从源码构建到K8s运行-完整手册](docs/从源码构建到K8s运行-完整手册.md)》可以自己构建全部镜像。v1.4.6 及以前的部署上线方案照旧按各自的标签使用。

| 文档 | 给谁 | 内容 |
|---|---|---|
| [docs/部署上线方案-v1.4.6.md](docs/部署上线方案-v1.4.6.md)（[在线查看](https://sqlrush.github.io/gh_gs_k8s_agent/deploy/v1.4.6/)） | 项目经理 / 各方团队 | **从拉代码到部署上线的完整方案**（agent-v1.4.6）：**Top SQL 只列业务 SQL、回答里不出现系统 SQL**；两份根提示词、根规范随镜像（推镜像前换成行内正式规范，第 6.1 节）；系统组成与安全设计、各方分工与检查单、构建（或直接拉我方发布的镜像）、白名单导入、部署、开通、验收、固定池化、知识库、统一认证与前端、**发版台**（跳板机上一条命令起：资源扫描、变更预览确认、按槽位在线替换、冒烟验证）、知识库处置的「取代」、从 v1.4.3 / v1.4.2 / v1.4.1 / v1.4.0 / v1.3.x 升级、回滚、运维，附全部 128 条白名单脚本 |
| [发版台使用手册（带截图，在线查看）](https://sqlrush.github.io/gh_gs_k8s_agent/release-console/)（源 [docs/release-console/](docs/release-console/)） | 运维 | **发版台怎么用，每一步配界面截图**：准备与启动、资源配置、资源扫描、升级计划、变更预览确认、白名单核对、池子在线替换、冒烟、发布报告、暂停 / 续跑 / 回滚、常见问题 |
| [docs/发版台-运维手册.md](docs/发版台-运维手册.md) | 运维 | 同上的文字版：跳板机要求、启动、资源配置、扫描、发布 / 续跑 / 回滚、白名单核对两种方式、常见问题 |
| [docs/部署上线方案-v1.4.5.md](docs/部署上线方案-v1.4.5.md)（[在线查看](https://sqlrush.github.io/gh_gs_k8s_agent/deploy/v1.4.5/)） | 留档 | 上一版（agent-v1.4.5）的部署上线方案 |
| [docs/部署上线方案-v1.4.4.md](docs/部署上线方案-v1.4.4.md)（[在线查看](https://sqlrush.github.io/gh_gs_k8s_agent/deploy/v1.4.4/)） | 留档 | 上一版（agent-v1.4.4）的部署上线方案 |
| [docs/部署上线方案-v1.4.3.md](docs/部署上线方案-v1.4.3.md)（[在线查看](https://sqlrush.github.io/gh_gs_k8s_agent/deploy/v1.4.3/)） | 留档 | 上一版（agent-v1.4.3）的部署上线方案 |
| [docs/部署上线方案-v1.4.2.md](docs/部署上线方案-v1.4.2.md)（[在线查看](https://sqlrush.github.io/gh_gs_k8s_agent/deploy/v1.4.2/)） | 留档 | 上一版（agent-v1.4.2）的部署上线方案 |
| [docs/部署上线方案-v1.4.1.md](docs/部署上线方案-v1.4.1.md)（[在线查看](https://sqlrush.github.io/gh_gs_k8s_agent/deploy/v1.4.1/)） | 留档 | 上一版（agent-v1.4.1）的部署上线方案 |
| [docs/部署上线方案-v1.4.0.md](docs/部署上线方案-v1.4.0.md)（[在线查看](https://sqlrush.github.io/gh_gs_k8s_agent/deploy/v1.4.0/)） | 留档 | 上一版（agent-v1.4.0）的部署上线方案 |
| [docs/delivery/白名单脚本清单.md](docs/delivery/白名单脚本清单.md) | 中间件团队 | 184 条诊断脚本的用途、参数与 SQL 全文；全量 `scripts.sql` 与历次升级增量都在 `docs/delivery/`（诊断技能包的 `whitelist/` 里是同一份）；管控 API 登记 `scripts-api.sql`（104 条）也在 `docs/delivery/` |
| [docs/delivery/v1.7.0-巡检部署说明.md](docs/delivery/v1.7.0-巡检部署说明.md) | 平台管理员 / 存储管理员 / 触发方开发 | **巡检（v1.7.0 起）**：组成、部署前要做的五件事、NAS 目录与读写身份、结论文件 `report.json` 字段、容量估算、触发接口五步与鉴权、并发与会话清理、健康检查与积压告警、配置项、升级与回滚 |
| [docs/delivery/v1.7.0-GRMP管控API登记需求.md](docs/delivery/v1.7.0-GRMP管控API登记需求.md) | GRMP 开发与评审 | 管控平台（GaussDB 管理面、TPOPS）只读接口经 GRMP 调用：为什么经 GRMP、登记格式、GRMP 要做的事、两个接口的报文、首期申请的 104 个接口清单与联调步骤 |
| [docs/从源码构建到K8s运行-完整手册.md](docs/从源码构建到K8s运行-完整手册.md) | 实施 / 运维 / 开发 | 从拉代码（本仓库）、构建镜像、推仓库，到部署进 K8s、开通工号、对话里跑通健康检查；可选的固定池化。每步带实测输出 |
| [docs/前端对接接口说明.md](docs/前端对接接口说明.md) | 前端 | 接入后端的全部接口（v1.1）：身份与网关行为、对话接口与事件流、报告接口、大盘链接格式、回答正文的渲染与版式、联调清单 |
| [docs/智能体验收方案.md](docs/智能体验收方案.md)（[在线查看](https://sqlrush.github.io/gh_gs_k8s_agent/acceptance/)） | 后端 / 项目经理 | **每次升级智能体怎么验收**：11 个方面 53 道题、每题的评分标准（版式、工具、要点、处置、引用、禁止项）、三层评分、失分归因到工具 / 提示词 / 模型、发版门槛；题库在 [acceptance/](acceptance/) |
| [docs/仓库结构说明.md](docs/仓库结构说明.md) | 后端 / 前端 / 双方的编码智能体 | 逐个目录说明每个文件的作用、改什么去哪里 |
| [docs/](docs/) 其余手册 | 实施 / 运维 | 《部署手册-从零到上线》《版本说明》《参数手册》《快速搭建-K8s》《快速搭建-Fuyao沙箱》《对接清单-各方要做什么》《接入手册-SSO与K8s》《固定池化手册》《功能清单-容器版》《单机演示-不用K8s》《现场测试-模拟SSO》《命令卡-测试环境搭建》，与离线包里的 HTML 手册同源 |
| [docs/api/](docs/api/) | 前端 / 后端 | 机器可读的接口定义：`opencode-1.18.27-openapi.json`（对话接口全集）、`reports-contract.json`（报告字段契约，后端单测逐条核对） |
| [docs/delivery/回答模板化-交付说明.md](docs/delivery/回答模板化-交付说明.md) | 平台 / 中间件 / 前端 | 回答模板化（2026-10-26）要做的事：白名单增量 3 条、镜像升级、前端第二种颜色、装后冒烟 |
| [docs/reports/answer-template-comparison-20261026.html](https://sqlrush.github.io/gh_gs_k8s_agent/reports/answer-template-comparison-20261026.html) | 双方 | 回答模板化前后对比：同一组 11 道题在测试环境改造前后各问一次，格式检查、耗时、生成量与原文并排（在线查看） |
| [docs/reports/qa-flow-v1.4.10-20261109.html](https://sqlrush.github.io/gh_gs_k8s_agent/reports/qa-flow-v1.4.10-20261109.html) | 双方 / 项目经理 | **一次提问的全流程：步骤、耗时与 token**（agent-v1.4.10 测试环境实测，9 道代表性题目各问 2 次）：从提问进入到回答结束的 14 个步骤、每步每题平均耗时与 token、时间与 token 的构成、一道题逐轮拆解、工具与中间件调用（在线查看） |
| [docs/reports/agent-v1.8.0-evaluation-20261231.html](https://sqlrush.github.io/gh_gs_k8s_agent/reports/agent-v1.8.0-evaluation-20261231.html) | 双方 / 项目经理 | **agent-v1.8.0 评分报告**：58 道题、176 次作答，由 Astra 6.3、Neon、Opus 5.6 各自独立评分；含总分、各题型与六个评分项的得分、主要丢分原因、与 1.7.8 的对比、每题得分和改进建议（在线查看） |
| [docs/reports/agent-v1.8.0-vs-v1.7.9-20261231.html](https://sqlrush.github.io/gh_gs_k8s_agent/reports/agent-v1.8.0-vs-v1.7.9-20261231.html) | 双方 / 项目经理 | **agent-v1.8.0 与 1.7.9 对比报告**：同一批 58 道题、每版 176 次作答，三家评委独立评分；含总分变化与可靠程度、各题型与六个评分项的变化、涨跌原因、每题对比和改进建议（在线查看） |
| [docs/solutions/kunpeng-pool/index.html](https://sqlrush.github.io/gh_gs_k8s_agent/solutions/kunpeng-pool/) | 项目经理 / 售前 | **基于鲲鹏服务器的池化方案**（技术分析稿）：一次提问从浏览器到硬件的全链路与各段时间占比、模型推理 84.7% 的拆解与鲲鹏加速、全链路中鲲鹏参与的步骤与优势（数值待填）（在线查看） |

## v1.5.0 起：Fuyao 沙箱运行模式（预览）

后端新增第三种运行模式：每个用户的诊断环境、知识库管理员的导入环境各由 openFuyao 平台的一台微型虚拟机（沙箱）承载，
网关通过平台接口按需建、暂停、恢复、删除；集群里新增状态服务（替沙箱读写 NAS）与凭据代理服务（持有中间件令牌与模型密钥，密钥不进沙箱）；
另有资源大盘（运维管理员看沙箱容量、承载 Pod、组件与工号分布）。按需、固定池化两种模式照旧可用，改配置 `RUNTIME_MODE` 切换。

**预览**：平台的三项安全前提（envd 认证、沙箱出网限制、OpenSandbox 认证）落实之前，只用于测试环境（测试账号、测试库、模拟中间件），不接生产数据库与真实的中间件令牌。

| 交付物 | 内容 | 用在 |
|---|---|---|
| 7 个 Docker 镜像（含发版台） | `ghcr.io/sqlrush/gaussdb-agent-{gateway,frontend,runtime,kb-import,kbstd,inspect}:agent-v1.7.9-oc1.18.27`（amd64 / arm64 双架构；`inspect` 是 v1.7.0 新增的巡检镜像），发版台 `gaussdb-agent-release`；离线包里同样有 | K8s 集群：网关、前端、状态服务与凭据代理服务（runtime 镜像不同入口）、标准知识库安装 Job、巡检（普通 Deployment，不进沙箱） |
| 2 个沙箱模板镜像 | `ghcr.io/sqlrush/gaussdb-agent-{runtime-e2b,kb-import-e2b}:agent-v1.7.9-oc1.18.27`（GHCR 上只出 arm64）；离线包里是同内容的 OCI 包 `gaussdb-agent-v1.7.9-oc1.18.27-e2b-arm64.oci.tar`，v1.7.0 起另有 amd64 的 `gaussdb-agent-v1.7.9-oc1.18.27-e2b-amd64.oci.tar`。从 GHCR 拉的要先导出成 OCI 包，做法见部署手册 §2.3。两个模板镜像预装了平台建模板要的系统包，模板构建主机不通外网也能注册 | 在平台的模板构建主机上注册成诊断、导入两种沙箱模板 |
| 模板注册脚本 | 本仓库 [`e2b/`](e2b/)（两个脚本与离线包 `e2b/` 相同，`Dockerfile.e2b` 含 2026-11-28 补发修复）：`e2b/scripts/build-e2b-template.py`、`e2b/scripts/oci-serve.py`、`e2b/docker/Dockerfile.e2b`（`--from-oci` 用上面的 OCI 包，本机起临时只读仓库供平台拉取） | 模板构建主机（root） |

| 文档 | 给谁 | 内容 |
|---|---|---|
| [v1.7.9 修改说明](docs/delivery/v1.7.9-修改说明.md) | 实施 / 运维 / 前端 | 新旧结论逐条对照、巡检登录哪个库、验证结果与边界 |
| [v1.7.9 安装与环境变量说明](docs/delivery/v1.7.9-安装与环境变量说明.md) | 实施 / 运维 | 升级步骤、业务库连接权限、自检与回退 |
| [v1.7.8 修改说明](docs/delivery/v1.7.8-修改说明.md) | 实施 / 运维 / 前端 | 相对 v1.7.6 的变化、现场怎么验证、验收题对比结果与边界 |
| [v1.7.8 安装与环境变量说明](docs/delivery/v1.7.8-安装与环境变量说明.md) | 实施 / 运维 | 升级步骤、Fuyao 模板重新注册、自检与回退 |
| [v1.7.6 交付手册](docs/delivery/v1.7.6-交付手册.md) | 实施 / 运维 / 前端 | 巡检短回复、NAS 完整报告、自建镜像接入、升级回退和验收记录 |
| [v1.7.5 安装与环境变量说明](docs/delivery/v1.7.5-安装与环境变量说明.md) | 实施 / 运维 | 升级分支、巡检权限、取证预算、知识库只读挂载、自检与回退 |
| [docs/delivery/v1.7.3-安装与环境变量说明.md](docs/delivery/v1.7.3-安装与环境变量说明.md) | 运维 / 自有环境安装人员 | **环境变量全表与安装要点**（v1.7.3，以 v1.7.1 那份为底稿更新；v1.7.1 那份仍在 `docs/delivery/`）：生产问题知识库包的安装（第五节）、按发布代码核对的 98 个环境变量（起始版本、默认值、容器版与自有环境各自怎么设）、容器版 `agent-config` 全部键与 Secret、自有环境的 `export` 示例与 opencode 权限规则（含 `$GSDB_SKILLS_DIR` 变量写法）、常见报错对照 |
| [docs/Fuyao沙箱部署手册.md](docs/Fuyao沙箱部署手册.md) | 运维 / 平台管理员 | **从零到上线的完整步骤**：部署前检查（平台与安全前提、网络连通矩阵、资源测算）、导入镜像、注册模板、建沙箱组、Secret 与配置、现场 overlay、上线验证、升级与回退、扩容、日常运维、排查、卸载 |
| [docs/Fuyao沙箱手册.md](docs/Fuyao沙箱手册.md) | 运维 / 后端 | Fuyao 模式的形态、生命周期（按需建、闲置暂停、保留期删除）、数据怎么进出 NAS、运维接口与排查 |
| [docs/Fuyao压测手册.md](docs/Fuyao压测手册.md)（[在线查看](https://sqlrush.github.io/gh_gs_k8s_agent/fuyao-loadtest/)） | 运维 / 测试 | **模拟多人（默认 200）同时登录并各建一台沙箱**：工具在 [`tools/fuyao-loadtest/`](tools/fuyao-loadtest/)；占位令牌准备、集群内压测 Pod、冒烟与正式压测、清场，结果文件与各项指标怎么看、结果分类与常见原因，附不需要集群的本地验证与实测数据 |

## 组成

| 组件 | 镜像 | 形态 | 说明 |
|---|---|---|---|
| 接入网关 | `gaussdb-agent-gateway` | Deployment，2 副本 | 认工号（上游 SSO 加的头 + 信任凭据）、按工号分配用户环境、反向代理对话与报告；控制 API `/admin/*` |
| 用户环境 | `gaussdb-agent-runtime` | 每人一个 Pod，或固定池化的槽位 | opencode 1.18.27 + 21 个诊断技能 + 知识库只读查询；凭据代理（中间件令牌、签名私钥、模型 Key 不进模型所在的容器） |
| 知识库导入环境 | `gaussdb-agent-kb-import` | 每个知识库管理员一个 | 知识库导入、入库前标准化、官方文档集（CHM）导入；内网网页剪藏（书签 → 剪藏页 → 导入环境）、扫描件 PDF 看图转录、PPT 导入 |
| 标准知识库 | `gaussdb-agent-kbstd`（我方发布） | 部署时跑一次的 Job | GaussDB 官方文档集，`kubectl apply` 后自动装进知识库（同版本跳过、不碰本行知识） |
| 发版台（可选） | `gaussdb-agent-release`（我方发布） | 跳板机上的容器，不进 K8s | 首次部署、升级、回滚：发布前扫描资源、变更预览由运维确认、固定池化按槽位在线替换、冒烟验证；见《发版台运维手册》 |
| 巡检（v1.7.0 起） | `gaussdb-agent-inspect` | Deployment，固定 1 副本 | 给一个实例（可带一条告警或一句话）自己取证、给结论，不反问、不做任何变更；结论写进 NAS 的 `inspect/` 永久留档；接口端口 4097（HTTP Basic），供告警平台、运维门户、定时任务调用；4097 只返回总结和完整状态行，见 [v1.7.6 接口说明](https://sqlrush.github.io/gh_gs_k8s_agent/delivery-v1.7.6/#s2) |
| 大盘前端 | `gaussdb-agent-frontend` | Deployment | 诊断大盘、资源大盘的静态页面（`frontend/`），经网关 `/dash/*` 访问；门户页面按《前端对接接口说明》接入 |
| NAS | — | 一个 RWX 卷 | 唯一的状态所在：`users/<工号>/`（会话、报告）、`kb/`（知识库与索引 `kb/index/store.sqlite`）、`inspect/`（巡检结论，v1.7.0 起） |

## 目录

```
agent/       技能代码:common/ 公共模块(含 timing/ 交互耗时报告)、skills/ 技能、grmp_middleware/ 中间件客户端与模拟服务、
             scripts/registry/ 白名单脚本定义、tests/ 单测
docker/      Dockerfile(runtime / kb-import / gateway / kbstd / release / e2b 沙箱模板)、容器启动脚本、凭据代理、固定池化的管家与槽位程序
frontend/    大盘前端(诊断大盘、资源大盘)的静态页面
gateway/     接入网关
k8s/         base/ 部署清单;fuyao/ Fuyao 沙箱模式;templates/ 网关建 Pod 的模板;overlays/ 现场覆盖;release/ 发版台;tools/ 现场工具;local/ 本地测试集群
release/     发版台(首次部署、升级、回滚)与离线包元数据
scripts/     构建、离线打包、模板注册(build-e2b-template.py、oci-serve.py)、测试集群与端到端脚本
e2b/         Fuyao 沙箱模板材料(与离线包 e2b/ 相同)
tools/       辅助工具:fuyao-loadtest/ Fuyao 模式压测(多人同时登录建沙箱,用法见 docs/Fuyao压测手册.md)
docs/        面向客户的手册、白名单(delivery/)、接口定义(api/)、各版部署页
acceptance/  智能体版本验收:题库、夹具、跑题评分出报告
delivery/    转化脚本:从发布标签生成 diag / kbimport / inspect 三个技能包分支
```

`frontend/` 自 v1.5.0 起是我方大盘前端（`gaussdb-agent-frontend` 镜像）的源码，随发布标签同步；前端方的门户页面按《前端对接接口说明》对接，如需放在本仓库，另建目录并在下表登记。

## 分工与协作约定

| 范围 | 负责方 | 目录 |
|---|---|---|
| 后端：网关、用户镜像、技能、大盘前端、部署清单、发版台、构建与打包脚本、沙箱模板材料、验收题库 | 我方（开发仓库同步） | `agent/`、`docker/`、`frontend/`、`gateway/`、`k8s/`、`release/`、`scripts/`、`e2b/`、`acceptance/`、`delivery/` |
| 前端：门户页面 | 前端方 | 另建目录并登记 |
| 接口：对话 / 报告接口、事件、链接格式、报告字段契约 | 双方共同 | `docs/前端对接接口说明.md`、`docs/api/` |

- **接口变更走契约**：后端改报告字段、前端要用新字段，都先改 `docs/api/reports-contract.json` 与接口说明，再改代码，三者在同一个提交里；
  契约测试 `agent/tests/test_frontend_contract_units.py` 会拦住不一致。不兼容的改动要升接口版本（接口说明第 10 章）。
- **提交信息**：`<类型>(<范围>): <中文说明>`，类型用 `feat` / `fix` / `refactor` / `docs` / `test` / `chore` / `perf` / `ci`。
- **合入前测试全绿**（见下）。前端方的测试放在 `frontend/` 下，自带运行方式。
- **本仓库公开**：不提交任何凭据（模型 Key、中间件令牌、SM2 私钥、信任凭据）、客户名称与地址、客户文档原文。
  这些都只在部署时以 Secret / ConfigMap 注入。

## 测试

在仓库根目录（Python 3.10 以上）：

```bash
python3 -m venv .venv && source .venv/bin/activate      # 必须激活:部分测试会直接调用 PATH 里的 python3
pip install pytest PyYAML cryptography psycopg2-binary sqlite-vec pillow pycryptodomex
python -m pytest -q
```

七组测试：`agent/tests/`（技能与公共模块）、`docker/tests/`（容器程序）、`gateway/tests/`（网关）、`release/tests/`（发版台）、`scripts/k8s/tests/`（部署脚本与清单守卫）、`delivery/tests/`（转化脚本）、`acceptance/tests/`（验收题库）。
需要真实数据库的用例（标记 `live`）没配连接时自动跳过。

## 许可

技能代码见 `agent/LICENSE`（Apache License 2.0）与 `agent/NOTICE`。
