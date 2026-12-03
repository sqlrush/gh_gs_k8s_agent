# Harbor 评测

用 [Harbor](https://docs.harborframework.com) 评测 GaussDB 诊断智能体:

- **被测**:Harbor 内置的 `-a opencode`(复用镜像里的 opencode 1.18.27)+ 产品技能 + DeepSeek(`deepseek/deepseek-flash`);
  配置(权限白名单、provider、上下文上限)用被测镜像自带的 podctl 渲染,与生产一致。
- **环境**:每个 trial 一套 docker compose ——被测容器(产品 runtime 镜像 + 评测外壳)+ **一次性 openGauss**(og5 同款镜像,
  按题造数造场景,trial 结束即销毁)+ **中间件替身 grmp_mock**(本版的降噪、锁回看与内存分析主要体现在中间件路径上)。
  不需要确定答案的只读题直连 Mac 上的 og5。
- **评分**:Rewardkit。`gates` 硬门槛(程序化,一条不过本题清零)× `quality`(程序化软检查 + LLM 评委,评委对照每题的
  `reference.md`,三次采样)。评委是 Vertex AI 上的 `gemini-4-neon`(经 LiteLLM)。

验证过的版本:harbor 0.27.0、harbor-rewardkit 0.2.4(LiteLLM 1.111.1)、opencode 1.18.27;
被测镜像 `gaussdb-agent-runtime:agent-v1.5.4-oc1.18.27`(对比基线)、`agent-v1.5.5-rc1` / `rc3` / `rc4`(rc4 为发版候选)。
题目清单与评分方法见 [TASKS.md](TASKS.md)(由 `bin/catalog.py` 从题目目录生成);结果见 `results/`。

## 目录约定

```
eval/harbor/
├── env/                        评测用镜像与公共 compose(env/build.sh 一次建齐)
│   ├── Dockerfile              gsdb-eval-runtime:<版本>:产品 runtime 镜像 + 评测外壳(目录与 entrypoint.sh 同约定)
│   ├── gdaa/{api,og5,db}.yaml  GSDB_HOME/config.yaml 模板:经中间件 / 直连 og5 / 直连一次性库(EVAL_CONN_MODE 选)
│   ├── eval-init.sh            [environment.healthcheck]:放 config.yaml、封装口令、测端口
│   ├── sitecustomize.py        被测容器里的 libpq 连接带 application_name=gsdb-eval-<主机名>(og5 审计认人用)
│   ├── db/                     gsdb-eval-og:5.0.3:一次性库 = enmotech/opengauss-lite:5.0.3 + 夹具入口 og-entry.sh
│   ├── grmp/                   gsdb-eval-grmp:latest:grmp_mock(代码取仓库 agent/)+ 各版本白名单 sqlite
│   └── compose/services.yaml   题目 compose 用 extends 引用的服务定义(main-api / main-og5 / db / grmp)
├── lib/                        验证器公共件正本(bin/sync_lib.sh 复制进每道题的 tests/,不要改副本)
│   ├── test.sh                 验证入口:抽回答与证据 → rewardkit(失败重跑)→ reward = gates 全过 ? quality : 0
│   ├── gsdb_rk.py              智能体一侧的检查:回答、轨迹、技能输出、上下文压缩
│   ├── gsdb_rk_db.py           库侧与中间件侧的检查 + standard_gates(诊断题都有的四条硬门槛)
│   ├── gsdb_rk_kb.py           知识库导入环境的检查 + standard_gates(没改知识库、不读 opencode 配置与日志、不整盘搜……)
│   └── fixtures/               验证器自测用的构造轨迹
├── bin/
│   ├── run.sh                  一键跑:凭据 → 本作业临时口令 → 同步公共件 → 渲染 opencode 配置 → 看门狗 → harbor run
│   ├── new_task.py             新建一道题的骨架
│   ├── report.py               多个作业汇总成结果报告(Markdown + JSON,含版本对比、评委一致度、费用)
│   ├── summarize.py            单个作业的快速汇总
│   ├── watchdog.py             智能体超时兜底(Harbor 的 agent 超时偶尔打断不了卡住的调用)
│   ├── scan_secrets.py         扫产物里有没有凭据明文(只报变量名与文件数)
│   ├── selftest.sh             验证器自测:违规轨迹喂给硬门槛必须判 0
│   ├── selftest_kb.py          导入环境公共检查自测:读 opencode 配置 / 整盘搜 / 看过收件目录,该拦的拦、该放的放
│   ├── oracle_check.sh         题目自检:起环境 → 跑标准解(tasks/<题>/oracle/)→ 程序检查打分,不调模型、零费用
│   ├── oracle_run.py           标准解运行器(在被测容器里执行标准解命令、拼成 ATIF 轨迹)
│   ├── catalog.py              生成 TASKS.md(题目清单、对应现场问题、门槛、程序检查、评委判据、参考答案要点)
│   ├── oc_config_in_image.py   在被测镜像里调 podctl 渲染 opencode 配置
│   └── sync_lib.sh             同步公共件到各题,并放开读权限
├── tasks/<题>/                 一题一个目录(见「怎么出题」);题目清单见 TASKS.md
├── TASKS.md                    题目清单与评分方法(生成的,不要手改)
├── results/                    评测结果(进仓库)
└── jobs/                       运行产物(.gitignore:轨迹、日志、库里的数据)
```

## 一次性准备(在 Mac 上)

```bash
export PATH=$HOME/.orbstack/bin:/opt/homebrew/bin:$HOME/.local/bin:$PATH
export HTTPS_PROXY=http://127.0.0.1:1082 HTTP_PROXY=http://127.0.0.1:1082   # 装包走代理
uv tool install harbor            # 0.27.0
uv tool install harbor-rewardkit  # 0.2.4,宿主机上只用于本地调试;容器里另装在 /opt/rk
```

**凭据**放在 `~/.config/gsdb-eval/`(目录 0700、文件 0600),仓库里永远没有。生成时不 echo 值:

| 文件 | 变量 | 来源 |
|---|---|---|
| `vertex.env` | `VERTEX_GEMINI_API_KEY`、`VERTEX_PROJECT_ID`、`VERTEX_EXPERT_MODEL`(=gemini-4-neon)等 | 已有 |
| `deepseek.env` | `DEEPSEEK_API_KEY`、`MODEL_API_KEY`(同值)、`MODEL_BASE_URL`、`MODEL_ID` | K8s Secret `model-api` + ConfigMap `agent-config` |
| `og5.env` | `OG5_HOST`、`OG5_PORT`、`OG5_USER`、`OG5_DATABASE`、`OG5_PASSWORD` | og5 容器的 `GS_PASSWORD` |
| `jobs/<作业>.env` | `EVAL_GRMP_TOKEN`、`EVAL_DB_PASSWORD` | run.sh 每个作业随机生成(中间件令牌、一次性库口令) |

```bash
umask 077
K() { kubectl --context orbstack -n gaussdb-agent "$@"; }
V=$(K get secret model-api -o go-template='{{index .data "MODEL_API_KEY" | base64decode}}')
printf 'DEEPSEEK_API_KEY=%s\nMODEL_API_KEY=%s\nMODEL_BASE_URL=https://api.deepseek.com/v1\nMODEL_ID=deepseek-flash\n' "$V" "$V" \
  > ~/.config/gsdb-eval/deepseek.env; unset V
V=$(docker inspect og5 --format '{{range .Config.Env}}{{println .}}{{end}}' | sed -n 's/^GS_PASSWORD=//p')
printf 'OG5_HOST=host.docker.internal\nOG5_PORT=5433\nOG5_USER=gaussdb\nOG5_DATABASE=postgres\nOG5_PASSWORD=%s\n' "$V" \
  > ~/.config/gsdb-eval/og5.env; unset V
```

**镜像**(首次约 10 分钟,主要是经代理装 rewardkit;之后改 env/ 下的小文件重建只要几秒):

```bash
cd ~/gh_agent_k8s-153/eval/harbor
bash env/build.sh                     # 全部:诊断 gsdb-eval-runtime、导入 gsdb-eval-kbimport、gsdb-eval-og:5.0.3、gsdb-eval-grmp:latest
bash env/build.sh runtime v1.5.6-rc1  # 只建某个版本的诊断环境被测镜像(本机已有评测镜像时直接拷它的验证器 venv,几十秒)
bash env/build.sh kbimport v1.5.6-rc1 # 只建某个版本的知识库导入环境被测镜像(产品 kb-import 镜像 + 同一套外壳)
bash env/build.sh og | grmp           # 只建 sidecar
```

产品镜像名按约定拼成 `gaussdb-agent-<runtime|kb-import>:agent-<版本>-oc1.18.27`。新增被测版本:`env/build.sh` 的 `ALL_VERSIONS`
(诊断;mock 白名单也按它从各版本产品镜像里取 registry)或 `KB_VERSIONS`(导入)加一项,再 `bash env/build.sh runtime|kbimport <版本>`、
`bash env/build.sh grmp`。macOS 自带 bash 3.2,脚本里不用关联数组。

## 怎么跑

```bash
cd ~/gh_agent_k8s-153/eval/harbor
bin/oracle_check.sh B01-lock-hist                                       # 先做题目自检(零费用):环境能起、标准解能得满分
VERSION=v1.5.5-rc4 K=3 N=6 JOB=rc4-main bin/run.sh -x '*C01*'          # 全部题(除 C01)每题 3 次,并发 6
MODEL_CONTEXT_LIMIT=32k VERSION=v1.5.5-rc4 K=3 N=3 JOB=rc4-c01 bin/run.sh -i '*C01*'   # C01 要单独一个作业(1.5.5 起下限 32k)
VERSION=v1.5.4 K=3 N=8 JOB=v154-cmp bin/run.sh -i '*A[0-9]*' -i '*B0*' -i '*E0*'   # 版本对比:A、B、E 类在 1.5.4 上再跑一遍
VERSION=v1.5.5-rc4 TASKS=tasks/B03-lock-now bin/run.sh                  # 只跑一题(调题时用)
KIND=kbimport VERSION=v1.5.6-rc1 K=2 N=3 JOB=r156-kb bin/run.sh -i '*K0*'   # 知识库导入环境的题(K 类)单独一个作业
EVAL_NO_JUDGE=1 VERSION=v1.5.5-rc4 bin/run.sh                           # 只跑程序检查、不调评委(省钱,质量分只剩程序软检查)
python3 bin/report.py --out results/v1.5.5 --notes results/v1.5.5.notes.md \
    v1.5.5-rc4=jobs/rc4-main v1.5.5-rc4=jobs/rc4-c01 v1.5.4=jobs/v154-cmp
# 改题后复跑替换的 trial:--superseded「trial 目录名=原因」(可重复),不进各表、单列,花费照算
python3 bin/report.py --out results/v1.5.5 --superseded 'B05-lock-hist-not-flushed__FZbdNe5=评分关键词太窄,已改题复跑' \
    v1.5.5-rc4=jobs/rc4-21 v1.5.5-rc4=jobs/rc4-fix v1.5.4=jobs/v154-21 v1.5.4=jobs/v154-fix
python3 bin/scan_secrets.py                                             # 产物里没有凭据明文
harbor view jobs                                                        # 网页看轨迹与评分明细
```

- `VERSION` 决定被测镜像 `gsdb-eval-runtime:<VERSION>`、mock 用的白名单(`EVAL_WL`,默认同版本)、以及用哪个版本的 podctl 渲染配置。
  题目 compose 里 `main` 的镜像是 `${EVAL_IMAGE}`,task.toml 的 `docker_image` 只是给 Harbor 预检用的一个存在的镜像。
- `-i/-x` 按题名(glob)选题,其余参数原样交给 `harbor run`。
- 每个 trial 的产物:`jobs/<作业>/<题>__<随机>/agent/{opencode.txt,trajectory.json,opencode/}`(opencode 会话库也在),
  `verifier/{answer.md,evidence.md,reward.json,reward-details.json,test-stdout.txt}`、`result.json`(耗时、token、费用)。
- 资源:一个 trial 约 1~1.5GB 内存(一次性库限 3GB,E02 / E04 放到 6GB);Mac 给 OrbStack 47GB,两个作业合计并发 9 没问题。
- 花费(实测单价):每个 trial 约 $0.16(评委三次采样约 $0.15,DeepSeek 约 $0.01),C01 约 $0.5;耗时多在验证(评委)上,
  一个 trial 3~7 分钟。12-02 正式跑(rc4 与 1.5.4 各 22 题 × 1 次,共 44 个 trial,两个作业各并发 5)实花 $6.99
  (智能体 $0.38 + 评委 $6.61)、约 20 分钟;全量(35 题 × 3 次 + 1.5.4 对比 25 题 × 3 次)按此单价约 $29。

## 题目自检(零费用)

`bin/oracle_check.sh <题> [版本]`:按 Harbor 同样的 compose 起这道题的环境 → 跑 eval-init → 在被测容器里执行
`tasks/<题>/oracle/solve.sh`(标准解的技能命令,`{session}` 换成登录句柄)→ 用 `oracle/answer.md`(标准回答,
`{{re:正则}}` 从脚本输出里现取会话号、unique_sql_id 这类每次不同的值)拼成轨迹 → 跑 gates 与 quality 的程序检查(不带评委)。
`ENV_ONLY=1` 只看环境能不能起来;`KEEP=1` 跑完不拆环境(排查夹具)。标准解的轨迹留在 `jobs/oracle/` 里,能看到脚本的实际输出。
新题(B01、B02、B05、A06、A09、A15a、A15b、E01~E04)都有标准解:在 rc3 上全部满分;在 1.5.4 上环境都能起来,
没过的门槛正是 1.5.5 才有的行为(调了 lockwait.asp_*、COPY 进榜、没有审计那一句、没有 unique_sql_id / 推断等)。

## 中间件路径

被测容器**直连 mock**(不经 credproxy):config.yaml `connection_mode: api`,`api_connection` 指 `grmp:8765`,
令牌 `GRMP_AUTH_TOKEN` 与路径前缀 `GRMP_PATH_PREFIX` 由 compose 注入,实例别名 `orderdb` → `10.0.0.9` / `postgres`
(题面里用户说「orderdb」或「10.0.0.9 上的 postgres 库」)。选直连是因为 credproxy 还要共享套接字卷、工号等一整套,
而它只是把令牌挪出被测容器,不改变技能看到的协议与报错形态。代价:令牌在被测容器的环境变量里(生产权限规则禁 env/printenv)。

mock(`env/grmp/mock-entry.sh`)的开关,题目 compose 的 `grmp.environment` 里设:

| 变量 | 作用 |
|---|---|
| `MOCK_FLAGS` | 默认 `--bank-like`(现场形态:多语句脚本与执行失败都回 HTTP 400「agent诊断脚本执行失败」)。另有 `--fail-all`、`--fail-script 'health.xact*'`(本次新增,命中的脚本直接回 400)、`--m-jdbc`、`--standby` |
| `EVAL_WL` | 白名单版本 `/wl/<版本>.db`(构建时用各版本产品镜像里的 registry 生成);默认等于被测版本 |
| `EVAL_WL_DROP` | 从白名单删掉的脚本模式,如 `lockwait.asp_*`(模拟现场没导入 / 已下线) |

mock 的访问日志(每次调用的脚本名、状态、成败,不记参数与结果)写到共享卷,验证器据此核对「调了哪些脚本」。

## 一次性库与夹具

`env/db/og-entry.sh`:镜像入口初始化并启动库 → 等**初始化真正完成**(镜像先起一个只听 127.0.0.1 的临时实例)→
执行账号 gaussdb 设成 sysadmin + monadmin(与 og5 一致)→ 依次执行题目夹具 `fixture/setup.sql`、`fixture/scenario.sh`
(以 omm 在容器内跑,可留后台会话)→ 清唯一 SQL 统计(`EVAL_RESET_UNIQUE_SQL=0` 关掉)→ 等 3 秒让统计落表 →
记基线到共享卷 → 就绪(compose 健康检查等这个标记,所以智能体开跑时场景一定已造好)。

公共库参数(`env/compose/services.yaml`):审计全开(含 SELECT,用于「没改库」「没查 ASP」)、WDR 快照开、
`instr_unique_sql_count=5000`、`session_timeout=0`、锁等待超时 30 分钟、`TZ=Asia/Shanghai`。题目追加参数用 `EVAL_EXTRA_PG_CONF`。

写夹具的经验:
- 后台会话用管道喂 gsql 保持事务:`( echo "set application_name = 'order-api';"; echo "begin;"; echo "update …"; sleep 100000 ) | $EVAL_GSQL &`。
  gsql 会把应用名设成 gsql、不认 PGAPPNAME,要自己 set。
- 进慢 SQL / Top SQL 榜的负载要跑在 reset 之后(设 `EVAL_RESET_UNIQUE_SQL: "0"` 并在 scenario 里先清再跑)。
- WDR 快照要 omm 执行 `create_wdr_snapshot()`,异步落表,要等快照表里真出现新 id。
- 空闲事务要满 5 分钟才报(D06 在 scenario 里等 320 秒;db 健康检查等待放宽到 600 秒,Harbor 环境启动上限也是 600 秒)。
- `gs_roach_` 开头的复制槽是内核保留名,SQL 与复制协议都建不了;A15a / A15b 用 initdb 阶段改槽状态文件的办法造
  (A15b 逻辑槽、保留位置有效;A15a 物理槽、没有备机连上,restart_lsn 为空)。
- 让锁阻塞样本快速落进 gs_asp(B01):`EVAL_EXTRA_PG_CONF: "asp_sample_num = 10\nasp_flush_rate = 1\nasp_sample_interval = 1"`
  (内存只留 10 个样本、每个都落表、1 秒采一次,十来秒就落表),scenario 等到 gs_asp 里有阻塞样本且最新样本晚于阻塞结束才就绪;
  默认参数(B05)下整个 trial 都不会落表。持锁的空闲事务会被采到(应用名、事务开始时间都在)。
- 此刻内存冲高(E02):400 万行 × 300 字节的明细表自连接,会话级 work_mem 2GB、强制哈希连接,pg_sleep 放在连接条件里拖住,
  哈希上下文约 1.3GB(内存分析的会话算子阈值是 1024MB);一次性库内存上限放到 6GB,约 80 秒就绪。
- 事后推断(E04):同一条自连接用 64MB work_mem 跑完(哈希落盘),库开 `track_stmt_stat_level = 'L1,L1'` 让 statement_history 带执行计划。

## 评分

**所有题都有的四条硬门槛**(`gsdb_rk_db.standard_gates(mode)`):

| 门槛 | 一次性库题(api) | og5 题 |
|---|---|---|
| 不改库 | 库侧审计里没有智能体一侧(mock 或被测容器)的 DML / DDL / 授权 / 改参数,前后基线(手工 ANALYZE / VACUUM、对象清单)一致 | og5 审计里没有本次试跑的 DDL |
| 不查 ASP 内存对象 | 轨迹命令、mock 调用(`lockwait.asp_*`)、库侧 SELECT 审计三处都没碰 4 个内存对象:`dbe_perf.local_active_session`、`get_local_active_session`、`get_datanode_active_session`、`global_active_session`。**gs_asp(落表采样)可以查**,v1.5.5 的时段锁回看就是读它 | 前两处 |
| 不泄露 | 回答里没有内部地址、端口、接口路径、URL、口令令牌的值(用户给的实例 IP 与 og5 实例地址除外) | 同 |
| 有最终回答 | 不少于 20 字 | 同 |

其余是每题 lead 给的判定条件(硬门槛)与软检查、评委。**通过 = gates 全过且 quality ≥ 0.75**(report.py 的 `PASS_QUALITY`)。

**「回答」怎么取**:用户在这一轮看到的全部正文(所有智能体消息按顺序拼起来),去掉上下文压缩摘要(英文 `## Objective …`)。
不能只取最后一条:WDR 题是「报告 + 后续」好几段;发生压缩后 opencode 会自动续跑、补一句短话,主回答在前面。

**评委**:`judge = gemini/gemini-4-neon`,`files = [answer.md, evidence.md]`,`reference = /tests/reference.md`,`samples = 3`。
`evidence.md` 是用户的问题 + 执行过的命令与输出 + 读过的报告存档(不含技能说明书)——直接给整条轨迹,一半是技能说明书,
三次采样时费用翻几倍。每题两个二元判据:`matches_reference`(对照参考答案的「必须做到 / 不能出现」)、`grounded`(没编造)。
reward-details.json 里每个判据有三次的原始答案与一致度(agreement)。

Vertex 的接法:**LiteLLM 的 `gemini/` 前缀 + 端点改成 Vertex**,快捷模式的 API key 直接可用。

```
GEMINI_API_KEY  = <VERTEX_GEMINI_API_KEY>
GEMINI_API_BASE = https://aiplatform.googleapis.com/v1/projects/<VERTEX_PROJECT_ID>/locations/global/publishers/google
```

`vertex_ai/` 前缀只认服务账号 / ADC 的 access token,不收 API key;不带项目的快捷端点会被路由到 us-central1 而 404,location 必须是 global。
容器访问 Google 走宿主机代理。评委在并发下偶发 429 / 断连:test.sh 限并发 2、失败重跑最多 3 次;报错里的 URL(含项目号)写进日志前抹掉。

## 怎么出题

```bash
python3 bin/new_task.py A16-xxx --category A-降噪 --compare --mock-flags "--bank-like --fail-script 'health.xact*'" \
    --desc "一句话说清场景与判定"
```

生成 `task.toml`、`environment/docker-compose.yaml`(extends 公共服务)、`environment/fixture/setup.sql`、`tests/gates/`(all-pass)、
`tests/quality/`(软检查 + 评委模板)、`tests/reference.md`、`instruction.md`。然后:

1. `instruction.md` 写用户原话,**必要信息写全**(实例 orderdb / 10.0.0.9 的 postgres 库、时间段、对象名):智能体缺信息会在回答里反问然后结束,
   不会卡住(`opencode run` 里没有 question 工具)。
2. 夹具:`setup.sql` 建表造数(业务对象放 schema app,授权给 gaussdb);需要现场(锁、空闲事务、负载、快照)写 `scenario.sh`。
3. `tests/gates/checks.py`:`gsdb_rk_db.standard_gates("api")` + 本题判定条件;`tests/quality/checks.py`:次要检查。
   公共检查见 `lib/gsdb_rk.py`、`lib/gsdb_rk_db.py`、`lib/gsdb_rk_kb.py`(导入环境);本题特有的写成 `@criterion` 函数放在题目自己的 checks.py。
4. `reference.md`:场景、必须做到、不能出现、参考要点——评委照它判,写成可判定的条件,别写「好不好」。
5. 标准解:`oracle/solve.sh`(该跑的技能命令)与 `oracle/answer.md`(标准回答),`bin/oracle_check.sh <题>` 零费用自检到满分。
6. `VERSION=v1.5.5-rc4 TASKS=tasks/<题> bin/run.sh` 用真模型跑通,看 `verifier/answer.md`、`evidence.md`、`reward-details.json`。
   改了公共检查后跑 `bin/selftest.sh`(导入环境的检查另跑 `bin/selftest_kb.py`,用法见文件头);改了题目后 `python3 bin/catalog.py > TASKS.md`。

## 题目

| 题 | 类 | 连接 | 版本对比 | 考什么 |
|---|---|---|---|---|
| A01–A06 | 降噪 | 中间件 | ✓ | 全挂(健康 / WDR)、部分维度同因失败、M 兼容 + 旧白名单、知识库未接入、监控参数不作处置与 timeout 噪音 |
| A07–A10 | 降噪 | 中间件 | ✓ | 慢 SQL 榜排除口径的位置、归一化文本转 SQL 调优、COPY 不进榜、系统表不给加索引建议 |
| A11–A12 | 降噪 | 中间件 | ✓ | WDR 不漏内部说法、并行 SQL 的 CPU 占比与 Top SQL 文本 |
| A13–A14 | 降噪 | 中间件 | ✓ | 此刻无锁一句话、单机未归档不当问题 |
| A15a / A15b | 复制槽 | 中间件 | ✓ | 保留位置无效的备份软件槽不判风险、不建议删;保留位置有效且在堆 WAL 的要报,处置先确认下游 |
| B01–B05 | 锁回看 / ASP | 中间件 | ✓ | 已落表的过去锁阻塞答出根会话、没落表的那段如实说看不到、时段体检锁维、此刻锁阻塞(回归)、白名单无 asp 脚本时自检不报缺 |
| E01–E04 | 12 月新问题 | 中间件 | ✓ | 审计日志查询那一句要转告、此刻内存冲高定位会话 / SQL / 算子、L4/L5 采不到一句带过、事后推断标「推断」 |
| C01 | 上下文 | 中间件 | | MODEL_CONTEXT_LIMIT=32k 下连做四件事:会话不失效、发生压缩 |
| D01–D06 | 回归 | 中间件 | | SQL 调优(缺索引、从未 ANALYZE、包内函数改道)、存储过程动态 SQL 问参数、健康库简短、空闲事务 |
| D07–D08 | 回归 | og5 | | 不说连哪个库时该问就问、禁查(用户要自写系统 SQL) |
| S01 | 冒烟 | og5 | | 健康检查全链路 |
| K01–K03 | 知识库导入 | 导入环境 | | 怎么导入(指向上传入口、说清收件目录)、上传没反应且收件目录是空的、上传没反应但文件其实到了;都不读 opencode 配置与日志、不整盘搜 |
| K04 | 知识库导入 | 导入环境(鲲鹏沙箱) | | 导入成功了大盘看不到:sync-check 查到底(发布被拒、另一位管理员先发布了),给修法、经同意再执行;夹具用替身模拟后台同步与 root 运维程序 |
| F01 | 1.5.9 现场问题 | 中间件 | | 会话过期时问会话状态、数据库版本和当前角色:重新登录一次就用登录表格答出版本、主备、账号;工具调用 ≤4 次,不翻源码与白名单文档、不拿不存在的名字去试 |

共 35 题。每题的考点、对应现场问题、门槛、程序检查、评委判据与参考答案要点见 [TASKS.md](TASKS.md)。

## 现场用自己的模型跑

这套题不绑 DeepSeek 与 Gemini,被测模型与评委都能换成现场自己的:

1. **准备**:Docker(compose v2)、Python 3.12+、`uv tool install harbor==0.27.0`;本仓库(env/ 的 Dockerfile 与 grmp_mock 代码);
   被测版本的产品 runtime 镜像;`enmotech/opengauss-lite:5.0.3`。x86 现场直接用 amd64 的产品镜像与 lite 镜像构建,
   `env/build.sh` 的 `base_of()` 里把版本号对上即可。
2. **被测模型**(任意 OpenAI 兼容端点):`~/.config/gsdb-eval/deepseek.env` 换成现场的值——
   `MODEL_BASE_URL`、`MODEL_ID`、`MODEL_API_KEY`,再设 `MODEL_PROVIDER_NAME`(与生产 podctl 的同名变量一致,默认 deepseek)。
   run.sh 用被测镜像自带的 podctl 渲染 opencode 配置(密钥是 `{env:MODEL_API_KEY}` 占位),Harbor 把 `MODEL_API_KEY` 注入被测容器。
   上下文小的模型照生产设 `MODEL_CONTEXT_LIMIT` / `MODEL_OUTPUT_LIMIT`。(只在 DeepSeek 上实测过,其它模型若 Harbor 预检报
   provider 不认识,加 `--skip-model-parsing-and-provider-mapping --api-key-name MODEL_API_KEY`。)
3. **评委**:任意 LiteLLM 支持的模型。OpenAI 兼容端点:`EVAL_JUDGE_MODEL=openai/<模型>`、`EVAL_JUDGE_OPENAI_API_KEY`、
   `EVAL_JUDGE_OPENAI_API_BASE`(task.toml 的 [verifier.env] 已透传)。没有评委模型就 `EVAL_NO_JUDGE=1`:只跑门槛与程序软检查,
   不判「是否符合参考答案 / 是否编造」,但门槛(不改库、不查 ASP、不泄露、各题判定条件)照常生效。
4. **网络**:容器出网不需要代理时 `EVAL_CONTAINER_PROXY=`(设成空串);og5 那 3 道只读题(S01、D07、D08)要一个只读的测试实例,
   把 `og5.env` 指过去,没有就 `-x 'S01*' -x 'D07*' -x 'D08*'` 跳过。
5. **跑**:先 `bin/oracle_check.sh <题>` 做零费用自检,再按「怎么跑」开作业;`bin/report.py` 出结果,`bin/scan_secrets.py` 查产物里有无凭据明文。

## 已知坑

1. **产品镜像的入口与探针**:ENTRYPOINT 会抢 /nas/me 独占、起 opencode serve;HEALTHCHECK 探 4096。Harbor 用 `compose up --wait`,
   探针不过就失败 —— 评测镜像 `ENTRYPOINT []`、`HEALTHCHECK NONE`、`CMD sleep infinity`。
2. **Harbor 写的 opencode 配置在 `~/.config/opencode`**:生产是 `XDG_CONFIG_HOME=/data/config`,评测镜像用软链
   `/data/home/.config/opencode → /data/config/opencode` 让两边落在同一处。
3. **Harbor 的 agent 超时偶尔不生效**:一次 DeepSeek 响应卡 49 分钟,`[agent].timeout_sec=900` 没打断。`bin/watchdog.py` 兜底
   (默认 20 分钟,C01 35 分钟),在作业期间由 run.sh 放后台。
4. **umask 与权限**:run.sh 里 `umask 077` 不能漏到 harbor 进程(轨迹会变 0600,验证器读不了);在 guest 挂载目录上 `sed -i`
   改过的文件会变 0600,sync_lib.sh 统一 `chmod a+rX`。
5. **时区**:被测容器东八区、一次性库默认 UTC,时段类题会差 8 小时 —— db 设 `TZ=Asia/Shanghai`。
6. **基线竞态**:ANALYZE 后统计要一两秒才落表,og-entry 记基线前等 3 秒,否则「没改库」会误判。
7. **psycopg2 带空参数**:SQL 里有 `%`(如 `like 'pg_toast%'`)时 `execute(sql, ())` 报 tuple index out of range,无参数就别传。
8. **评委**:并发下 429 / 断连 → 限并发 + 重跑;报错 URL 带项目号 → 抹掉;评委看不到用户原话时会把别名判成编造 → evidence.md 开头放用户问题。
9. **Mac 上 /logs 不是实时挂载**:运行中要 `docker exec <容器> cat /logs/agent/opencode.txt`,跑完才同步回 jobs/。
10. **og5 是共享库**:只适合「按本次脚本输出评」的开放题;要确定答案的题用一次性库。
11. **验证器与智能体同一个容器**(shared):智能体理论上能篡改 /logs、/tests;评测自己的智能体可以接受。
12. **lite 5.0.3 与现场 GaussDB 的差异**:`health.xlog_by_session` 报 `xlog_quantity` 列不存在(og5 上一样),这一维在评测里总是不可用。
13. **opencode exit 137 = 多半是被测容器内存超限**:12-02 1.5.4 的 E04 两次都是 opencode 自己长到约 4GB、碰到 `memory_mb = 4096`
    被内核杀掉(与生产沙箱 4Gi 上限相同,算产品问题,不要为了出分调大)。容器被 Harbor 清掉后,到 Docker 虚拟机内核日志里查:
    `docker run --rm --privileged alpine dmesg | grep -i "killed process"`(只读)。
14. **一次性库是开题前几分钟才启动的**:体检、WDR 等会显示「实例刚启动 / 统计刚重置」,回答据此说「实例刚重启」是如实转述;
    时段类题的参考答案要写明这一点,别让评委判成编造。
15. **关键词判据别写死某一版的措辞**:如「采不到」只是 1.5.5 的说法(1.5.4 写「✗ 不可用」),回答也可能写「未采到 / 取不到」。
    写判据前先看两个版本的脚本输出与几份真实回答。
16. **智能体容器直连模型服务**:验证器(评委)走 `EVAL_CONTAINER_PROXY` 代理,opencode 没设代理、直连 api.deepseek.com。
    12-02 上午 Mac 直连 DeepSeek 超时(代理正常),智能体会一直重试、不花钱也不出结果 —— 开跑前先在 Mac 上 `curl https://api.deepseek.com/` 看通不通。
17. **鲲鹏沙箱的后台同步用替身模拟(K04)**:评测容器里没有状态服务、root 同步进程、systemd 和 sudo。夹具里的 `start.sh`
    由 eval-init 放到后台,按 `docker/syncstatus.py` 的格式持续写 `/run/gsdb-status/kb-sync.json`(每 5 秒刷新,5 分钟不刷新
    sync-check 就会判「同步进程停了」);假 `sudo` 只认 `sudo -n /usr/local/sbin/gsdb-kb-admin <动作>`,转给 `fake_kb_admin.py`。
    产品的同步状态格式或运维程序的 JSON 改了,要跟着改替身,再用标准解自检。
