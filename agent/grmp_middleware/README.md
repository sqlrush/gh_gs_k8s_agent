# grmp_middleware —— GRMP 协议兼容中间件（本地测试用）

行方（GRMP，高斯风险管控平台）是一个**白名单 SQL 执行网关**：skill 不能
随便发 SQL，只能执行预先注册好的脚本。这个目录是它的本地等价物，
让 skill 能在开发机上按现场环境的真实约束跑起来。

> ⚠️ **只能跑在开发机上。** 详见下面「安全边界」。

## 为什么要造这个

现场环境有两条硬约束，本地不复现就测不出来：

1. **只执行预注册脚本。** 没有脚本管理接口 —— 「由于安全原因，目前脚本仅能
   通过版本 dml 带出」。所以 explain 这类「用户临时给一条 SQL」的能力在行方
   那边根本递不进去，本地必须能重现这个失败，而不是本地跑得欢、上线才发现。
2. **所有值都是字符串。** 参数和结果都经 JSON 字符串往返，`bool("f")` 是
   `True`、`int("3704.0")` 抛异常、NULL 变成空串 —— 这三类坑只在字符串形态下
   出现。本地若拿到原生 int/bool，本地写出的解析代码到现场环境会全部失效。

## 目录内容

| 文件 | 作用 |
|---|---|
| `grmp_mock/` | 协议兼容的 HTTP 服务：两个接口、两种响应信封、MyBatis 分页对象 |
| `grmp_register.py` | 发布期注册工具，兼导出行方格式的 INSERT DML（含管控 API 条目，见下文） |
| `grmp_scenarios.py` | 四个业务场景验证（动态性能视图、大表取数、带绑定变量的执行计划、加索引） |
| `grmp_demo.sh` | 十个协议行为的演示脚本 |
| `grmp_gen_memanalyze.py` | memanalyze 的按实例脚本生成器 |

## 用法

```bash
export GRMP_AUTH_TOKEN=<任意 32 位十六进制串>   # 本地自己定，不是行方的令牌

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

导出会**拒绝**带上没有任何 skill 调用的脚本 —— 每一条 INSERT 都要灌进行方
生产库，行方得为它走变更评审。确实要带就加 `--include-unused`。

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

## 安全边界

**这个中间件刻意做成文本替换而不是绑定变量**，因为行方的中间件就是这么做的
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
