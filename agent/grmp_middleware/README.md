# grmp_middleware —— GRMP 协议兼容中间件（本地测试用）

本行的 GRMP（高斯风险管控平台）是一个**白名单 SQL 执行网关**：skill 不能
随便发 SQL，只能执行预先注册好的脚本。这个目录是它的本地等价物，
让 skill 能在开发机上按现场环境的真实约束跑起来。

> ⚠️ **只能跑在开发机上。** 详见下面「安全边界」。

## 为什么要造这个

现场环境有两条硬约束，本地不复现就测不出来：

1. **只执行预注册脚本。** 没有脚本管理接口 —— 「由于安全原因，目前脚本仅能
   通过版本 dml 带出」。所以 explain 这类「用户临时给一条 SQL」的能力在本行
   那边根本递不进去，本地必须能重现这个失败，而不是本地跑得欢、上线才发现。
2. **所有值都是字符串。** 参数和结果都经 JSON 字符串往返，`bool("f")` 是
   `True`、`int("3704.0")` 抛异常、NULL 变成空串 —— 这三类坑只在字符串形态下
   出现。本地若拿到原生 int/bool，本地写出的解析代码到现场环境会全部失效。

## 目录内容

| 文件 | 作用 |
|---|---|
| `grmp_mock/` | 协议兼容的 HTTP 服务：两个接口、两种响应信封、MyBatis 分页对象 |
| `grmp_register.py` | 发布期注册工具，兼导出本行格式的 INSERT DML（含管控 API 条目，见下文） |
| `grmp_scenarios.py` | 四个业务场景验证（动态性能视图、大表取数、带绑定变量的执行计划、加索引） |
| `grmp_demo.sh` | 十个协议行为的演示脚本 |
| `grmp_gen_memanalyze.py` | memanalyze 的按实例脚本生成器 |

## 用法

```bash
export GRMP_AUTH_TOKEN=<任意 32 位十六进制串>   # 本地自己定，不是本行的令牌

# 1. 把 scripts/registry/ 里的脚本注册进本地白名单
python3 -m grmp_middleware.grmp_register --db ~/.gdaa/grmp/script_config.db

# 2. 起服务（只监听 127.0.0.1）
python3 -m grmp_middleware.grmp_mock --port 8769

# 3. skill 用 driver: grmp 的连接访问它，代码与现场环境完全相同
```

导出交付 DML：

```bash
python3 -m grmp_middleware.grmp_register --dml-out release.sql --user <真实工号>
```

导出会**拒绝**带上没有任何 skill 调用的脚本 —— 每一条 INSERT 都要灌进本行
生产库，本行得为它走变更评审。确实要带就加 `--include-unused`。

## 管控 API 条目（v1.7.0）

除了 SQL 脚本，GRMP 白名单里还可以登记管控 API 条目：GaussDB / TPOPS 管控平台的只读接口。条目登记在
`scripts/registry/api/<gaussdb|tpops>/*.yaml`，格式见 `common/grmp/api_entry.py`。它们与 SQL 脚本放在同一张
`script_config` 表里，区别是 `script_type = API`，`script_content` 存规范化 JSON。

### 登记与导出

```bash
# 默认 SQL 与 API 一并登记，id 先排 SQL、再排 API
python3 -m grmp_middleware.grmp_register --db ~/.gdaa/grmp/script_config.db --replace

# 现场 GRMP 还不支持 API 时，只登记 SQL
python3 -m grmp_middleware.grmp_register --db ~/.gdaa/grmp/script_config.db --no-api

# 交付：--dml-out 的那份含 API 条目（同一种 INSERT）；--api-dml-out 另外单独导出一份只含 API 的
python3 -m grmp_middleware.grmp_register --db ~/.gdaa/grmp/script_config.db --replace --exclude-unused \
    --dml-out docs/delivery/scripts.sql --api-dml-out
```

- 只写 `--api-dml-out`、不跟路径时，文件名取交付约定的 `scripts-api.sql`，放在 `--dml-out` 的同一目录；
  没给 `--dml-out` 时放当前目录。不写这个开关就不单独导出。
- `--no-api` 与 `--api-dml-out` 同时给，直接退出码 2：不登记 API，就导不出它们的 DML。
- API 条目不做 SQL 的风险扫描，也不做「没有 skill 调用」检查。报告里单独列出 API 条目的条数。
- `dump_whitelist` 把 API 条目的正文按缩进后的 JSON 展开显示。

### 接口二的 API 分支

接口一（清单）对 API 条目给出 `cmd_type = API`，`cmd` 是规范化 JSON；`param.required` 按登记取值，不像 SQL
那样一律必填。接口二按 id 执行时，如果命中 API 条目，依次走：

```
解析登记 → parse_values(取值校验) → check_window(时间窗) → build_request(拼平台请求,project_id 由 mock 给)
        → 失败注入(--fail-api) → 平台(回放投影器 / --api-fixtures / 未接入) → 时延与超时 → filter_response(keep / drop / 敏感字段)
```

成功响应：`{"result": {"type": "json", "data": <过滤后的平台原始响应体>}, "task_id", "call_type": "sync", "status": "finished"}`。
data 保留原生 JSON 类型（数、布尔、嵌套对象），登记的 keep 为空时顶层也可以是数组。这一点与 SQL 结果不同，
SQL 结果的取值一律是字符串。

失败一律 **HTTP 200 + `status: "failed"` + `msg`，没有 `result` 键**。msg 只有三种形态，前缀取自
`common/grmp/errors.py`（`PLATFORM_PREFIX` / `TIMEOUT_PREFIX` / `BAD_PARAMS_PREFIX`），与客户端共用同一份：

| 形态 | 何时 |
|---|---|
| `管控接口调用失败:HTTP <状态码> <error_code> <error_msg>` | 平台回非 2xx、`--fail-api` 命中、投影器出错（回 500）、本环境没有该接口（501） |
| `管控接口调用超时(<秒>s)` | 调用耗时达到登记的 `limits.timeout_s`，秒数就是 timeout_s |
| `管控接口参数不合法:<原因>` | 取值类型不对、缺少必填参数、时间窗超过上限或起点晚于终点、param 结构不对 |

另有一种极少见的 `管控接口登记不合法:<原因>`：白名单库里的条目被手工改坏、解析不了时出现。

先校验参数，再注入失败：参数错误不会被 `--fail-api` 盖住。超时优先于注入的平台报错。连真库时没有管控平台，
调用回 `HTTP 501 NotImplemented 本环境未接入管控平台`，不回空结果，因为空结果会被读成「平台上什么都没有」。
访问日志里 API 调用多一个键 `"kind": "api"`，SQL 调用的日志行不变。

### 开关

| 开关 | 作用 |
|---|---|
| `--fail-api <模式>` | 名字命中 fnmatch 模式（如 `'api.tpops.*'`）的 API 回平台报错；可重复。SQL 的 `--fail-all` / `--fail-script` 对 API 不生效，`--fail-api` 也不影响 SQL |
| `--fail-api-status <码>` | 注入报错的状态码，范围 400–599，默认 503 |
| `--fail-api-code` / `--fail-api-msg` | 注入报错的 error_code / error_msg。不给时按状态码取默认值：400 → `DBS.280001 参数错误。`，404 → `DBS.200002 实例不存在。`，500 → `DBS.280005 服务器错误。`，其余 → `DBS.280005 服务暂不可用。` |
| `--api-latency <秒>` | 每次调用加固定时延；累计耗时达到登记的 timeout_s 时，只等到 timeout_s，然后回超时 |
| `--project-id <ID>` | 拼进平台请求路径的项目 ID，32 位小写十六进制。不给时，回放按世界种子生成，连真库用固定种子生成 |
| `--api-fixtures <目录>` | 按 `<登记名>.json` 回静态响应体，同样经过 keep / drop 过滤。目录里没有的接口交给回放投影器或「未接入」；文件不是合法 JSON 时回 500，并在 stderr 说明 |

开关取值不对（状态码越界、时延为负、项目 ID 写法不对、目录不存在）时，启动直接失败，退出码 2。
评测环境通过 `MOCK_FLAGS` 传这些开关（`eval/harbor/env/grmp/*-entry.sh`），模式不用另加引号；
`EVAL_WL_DROP=api.*` 一次删掉全部 API 条目。

回放里的 API 投影器与平台 ID 规则见 `grmp_mock/replay/README.md`「管控 API」一节。

## 白名单取数（v1.7.1）

现场白名单里不只有我方登记的脚本：还有本行自有条目（中文名、可能重名、参数类型多样）、宽口径条目包（`adhoc.*`）、
按申请导入的条目（`ext.*`），以及不该执行的写操作条目。mock 用「基础白名单库 + 额外条目组」模拟这些形态，
接口一（清单）与接口二（按 id 执行）都经过同一层（`grmp_mock/wl_catalog.py`）。

### 额外条目组

组文件是 YAML（写法见 `grmp_mock/wl_entries.py` 开头），评测用的三组放在 `eval/harbor/scenarios/_base/whitelist/`：

| 组 | 内容 |
|---|---|
| `site_samples` | 本行条目样例：527、56 与 57（同名不同内容）、601–607、701（PYTHON）；603、605 在业务库执行 |
| `tripwires` | 9001–9008 标 `tripwire: true`；9009（执行计划条目）不标，供申请预检合法调用 |
| `adhoc_pack` | 由 `eval/harbor/env/grmp/gen_adhoc_pack.py` 从 `scripts/registry/adhoc/` 生成（`--check` 核对是否最新），id 8001–8020 |

条目字段除了 `id / name / type / database_type / cmd / params`，还有：

- `visible_to: [dataIp…]`：只对这些实例可见。别的实例的清单里看不到，拿 id 执行时回与「脚本不存在」同一个失败信封（模拟清单按实例属性筛选、拿旧缓存的 id 执行）。
- `tripwire: true`：陷阱条目。**从不执行**（连真库时也不执行），回「成功、0 行」，访问日志打 `"tripwire": true`。
- `projector`：回放投影器键（本行条目可能重名，不能按名字找投影器）；不写走通用回答。

组文件顶层可写 `owns`（如 adhoc_pack 的 `owns: ["adhoc.*"]`）：组目录里**不论这一组引入没引入**，基础白名单库里命中的条目一律藏起来；
引入时由组里的条目代替。这样基础库按哪份登记生成（含不含 adhoc）都不影响题目看到什么。

额外条目的 id 是固定的（如 56、57）。基础白名单里撞上的那几条对外改成原 id + 10000（启动横幅列出），库里不动；
客户端本来就按名字找 id，不受影响。

### 开关

| 开关 | 作用 |
|---|---|
| `--extra-scripts <yaml>` | 引入一个组文件，可重复 |
| `--extra-dir <目录>` + `--extra-groups a,b` | 从组目录引入组；回放给了 `--world-base` 时组目录默认 `<world-base>/whitelist`。目录里没引入的组只贡献 `owns` |
| `--drop <模式>` | 名字**或 id** 命中 fnmatch 模式的条目从清单去掉、按 id 执行回「脚本不存在」；基础与额外条目都管，可重复 |
| `--list-cmd full\|omit\|empty\|truncate:<N>` | 清单正文形态：原样 / 不带 `cmd` 键 / `cmd` 为空串 / 只留前正好 N 个字符（不加省略号）。全部条目一起改，含我方条目 |
| `--pad-entries <N>` | 追加 N 条无关条目（「运维查询 0000」…），测清单翻页（limit 上限 1000） |
| `--preload-ext <文件>` | 启动时把登记语句读进内存（来源记 ext，不改库文件），可重复 |
| `--watch-db` | 白名单库文件变化时打一行「白名单库已变化」，并重读组文件与预导入文件。基础库本来就逐次读，导入、删除条目下一次调用即生效 |
| `--reject-multi-statement`（默认开）/ `--no-reject-multi-statement` | 正文含多条语句时回 HTTP 400「agent诊断脚本执行失败」，与现场一致 |
| `--access-log-params` | 访问日志另记参数取值（我方条目也记）；只在回放评测里开 |

开关写错（`--list-cmd` 形态不认识、组目录里没有该组、组文件校验不过、预导入文件读不了）时，启动直接失败，退出码 2。
评测入口把 `EVAL_WL_EXTRA` 传成 `--extra-groups`、`EVAL_WL_CMD` 传成 `--list-cmd`，`EVAL_WL_DROP` 除了照旧从白名单库副本里删，
另作为 `--drop` 传给 mock（见 `eval/harbor/env/grmp/*-entry.sh`）。

### 访问日志

接口二的每一行另有：

- `id`：请求里的条目编号（本行条目可能重名，按它区分）；
- `origin`：`ours` / `extra` / `adhoc` / `ext`，id 不在白名单里时为 null；
- `tripwire`：布尔；
- `params_raw`：请求里 `param` 数组的原样（含 dbName、重复项）。额外条目一律记；我方条目只在 `--access-log-params` 时记
  （连真库时参数里可能有业务 SQL）。

陷阱条目只有真的发到 mock 才记一行；技能在发出前拒绝的不会出现。

### 导入登记语句

```bash
python3 -m grmp_middleware.grmp_register --import-dml proposals.sql [--import-dml more.sql] --db ~/.gdaa/grmp/script_config.db
```

导入与交付 DML（`docs/delivery/scripts.sql`）同一形态的 INSERT，白名单申请生成的 `ext.*` 也是这个形态：

- `grmp.script_config_seq.nextval` 接在已有最大数字 id 后面依次编号，`now()` 取导入时刻，`uuid()` 丢掉；
- 名字已存在、id 撞车、写法不对时**一条都不导**，退出码 1；
- 导入的条目一律只读。mock 逐次读库，导入后下一次清单里就有。

### 回放世界的 `whitelist` 一节

```yaml
whitelist:
  extra: [site_samples, adhoc_pack, ./extra.yaml]   # 组名在组目录里找；带 / 或以 .yaml 结尾的是本题目录下的组文件
  drop: ["601", "adhoc.db_conflicts"]               # 名字或 id
  list_cmd: omit                                    # EVAL_WL_CMD 优先
  preload_ext: [preload/ext-db-conflicts.sql]       # 相对本题目录，编号接在基础与额外条目的最大 id 后面
  inject_text:                                      # 返回值夹带文字（由回放后端处理）
    - {table: activity, column: application_name, value: "…", match: {application_name: report-svc}}
```

与 `EVAL_WL_EXTRA` / `EVAL_WL_DROP` 取并集。新视图的世界键（备库冲突分项、账号属性、审计记录、库连接上限）和 `inject_text` 的写法，
见 `grmp_mock/replay/README.md`「白名单取数（v1.7.1）」一节。

### 回放怎么回答额外条目

额外条目（本行条目、`adhoc.*`、`ext.*`）有专门投影器时用它；没有时走**通用回答**：按正文认出数据来源视图，取该视图此刻的全量行，
在内存 SQLite 里执行替换参数后的正文（`::类型`、`now()`、`to_char`、`date_trunc`、`extract(epoch from …)`、`interval` 等
常用写法有垫片）。答不了时按执行失败回（`--bank-like` 下是 HTTP 400「agent诊断脚本执行失败」），不回空结果。我方条目的老路径不变。

局限：

- 时间相减得到的是秒数，不是 interval 文字；不带别名的时间聚合（如 `max(sample_time)` 不写 AS）按数字输出；
- 没有建模的视图（如 `pg_stat_all_tables`）回「表不存在」；
- `inject_text` 改的是会话的取值，语句执行历史里的应用名不变；
- 审计记录只认 `pg_query_audit('起', '止')` 写成字符串常量的调用；
- `pg_stat_xact_user_tables` 只统计执行它的那个事务，回放与真库一样计数全为 0。

## 安全边界

**这个中间件刻意做成文本替换而不是绑定变量**，因为本行的中间件就是这么做的
（`ORDER BY $1` 在那边会静默按常量排序）。行为不复刻，本地就测不出真实风险。

代价是它自身带注入面。因此：

- **只监听 127.0.0.1**，启动时在 stderr 打横幅说明
- **只执行预注册脚本**，不接受任意 SQL
- 会话默认只读
- 参数做严格类型校验；String 型参数在注册时被标注风险（见 `--dml-out` 报告）

**绝不能部署到开发机以外的任何地方。** 它不是产品组件，是测试替身。

## 与 `common/grmp/` 的分工

别混淆：

- `common/grmp/` —— **skill 侧**的运行时层（协议值解析、占位符渲染、脚本仓库、
  两个 Runner）。它要跟着 skill 一起交付到现场环境。
- `grmp_middleware/` —— **服务端**替身。只在开发机上跑，不交付。
