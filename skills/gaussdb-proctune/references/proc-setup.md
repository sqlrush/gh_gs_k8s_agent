# proctune / procinfo 安装与排错

## 一、前置条件

`gaussdb-proctune` 由本仓库的 Python 脚本运行。

- Python ≥ 3.9，并装好依赖：`python3 -m pip install -r requirements.txt`（`psycopg2` / `cryptography` / `PyYAML`）。
- 预检入口脚本 `proctune.py -h`（实际路径见 `docs/INSTALL-opencode.md` 或安装目录）。报缺依赖时按上面装齐。
- 安装到 OpenCode：见 `docs/INSTALL-opencode.md`。

## 二、配置连接

连接信息复用 `$GSDB_HOME`（与 SQL 优化族共用的连接+凭据存储），通过 `-c <name>` 选连接。新建 / 查看连接见 `docs/INSTALL-opencode.md` 第 1 步：

- 连接配置目录由 `GSDB_HOME` 指定。
- 已有连接：`cat "$GSDB_HOME/config.yaml"` 看 name 列表（不含密码）。
- 手工新建：写 `$GSDB_HOME/config.yaml` + 用本仓库 `common` 的 `save_secret` 加密口令（落 `$GSDB_HOME/credentials/<name>.enc`）。
- 非交互 / CI 场景用环境变量 `GSDB_PASSWORD`（旧 `GDAA_PASSWORD` 仍兼容）覆盖存储口令；`GSDB_HOME` 覆盖根目录。

口令以 AES-256-GCM 加密存储；`gaussdb-proctune` 全程只用 `-c <name>`，不构造含密码的连接串。验证连接可用：跑一次 `proctune.py collect -c <name> <schema.proc>`，能取到 `## Procedure Source` 即连通。

## 三、运行时归因的来源与口径

`## Runtime Attribution` 列两类线索，都来自已有的只读脚本，不需要额外开启什么：

- 此刻在执行这个过程的会话（会话快照，按过程名匹配正在执行的 CALL）：几份在跑、入参是否相同、是否互相阻塞。
- 过程里的语句在语句统计里的累计耗时（按总耗时排的前若干条，按语句正文对上过程源码的行号）。累计值从统计重置算起，不分哪一次调用。

语句统计里对不上过程里的语句时，报告写明两种可能：实例只统计顶层语句（需运维确认嵌套语句的统计口径），或这些语句不在前若干条里。
出问题那一次各条语句的耗时与计划，按报告里的「下一步」用 slowsql / topsql / sqltune 查。

## 四、症状对照表

| 症状 | 可能原因 | 处理 |
|---|---|---|
| `ModuleNotFoundError: No module named 'psycopg2'` | 缺 Python 依赖 | `python3 -m pip install -r requirements.txt` |
| `ModuleNotFoundError: No module named 'common'` | 没用安装脚本（漏拷 `common/`） | 重跑 `install-opencode.sh` |
| `no connection named 'xxx'` | 连接名未配置 | 见「二、配置连接」，核对 `$GSDB_HOME/config.yaml` |
| 连接失败（退出码 2） | host/port/凭据错或库不可达 | 跑一次 `proctune.py collect` 验证；确认网络与账号；或用 `GSDB_PASSWORD`（旧 `GDAA_PASSWORD` 仍兼容） |
| 权限不足（退出码 3） | 账号缺 `pg_get_functiondef` / `dbe_perf` / `gs_index_advise` / hypopg 权限 | 用有相应读取/调优权限的账号 |
| 「过程未找到」报告里写「ADM_SOURCE 兜底:没取到 —— 执行账号没有 ADM_SOURCE 的读权限」 | 库开了对象隔离，执行账号查不到 pg_proc，又没有 ADM_SOURCE 的读权限 | 由 DBA 决定是否给执行账号授 ADM_SOURCE 的读权限，或按报告里的 USAGE / EXECUTE 授权；授权后重跑（回答里写要做的事，不写授权语句） |
| `## Runtime Attribution` 写「这次没取到」或「没有对上」 | 账号读不到会话快照 / 语句统计，或实例只统计顶层语句 | 见「三、运行时归因的来源与口径」；照报告写的原因说明，按「下一步」查，查不到才按纯静态分析进行 |
| `## Verified Index Candidates` 显示无候选 | gs_index_advise 未发现，或合成值下无收益 | 用 `--bind <var=value>` 传真实值重验；或仅作未验证思路呈现 |
| 索引验证报「不可用」 | 实例未启用 hypopg / `enable_hypo_index` | 确认 OpenGauss 版本支持并启用；不支持则索引验证降级，命令仍成功 |
| 大量游标进 `## Skipped Cursors` | FOR UPDATE / 动态 / 参数化 / 包内 / REF CURSOR | 属预期：v1 仅自动改只读基础游标，其余转建议 |
| 语句超时（退出码 5） | 采证据/验证超过 `--timeout` | 增大 `--timeout`，或检查目标对象规模 |

## 五、与 sqltune 的关系

`gaussdb-proctune` 对游标 SELECT 的优化复用 gaussdb-sqltune 同一套机器（`Collect` / `VerifyIndexes` / `verify.py`）。若单独一条 SQL 的调优诉求，直接用 `/gaussdb-sqltune` 更直接；`gaussdb-proctune` 面向「过程内的游标 + 过程结构」整体分析。
