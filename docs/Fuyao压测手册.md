# Fuyao 压测手册：模拟多人同时登录并各建一台沙箱

> 适用于 Fuyao 沙箱运行模式（网关 `GATEWAY_RUNTIME_MODE=fuyao`），agent-v1.6.0 起。
> 工具在本仓库 [tools/fuyao-loadtest/](https://github.com/sqlrush/gh_gs_k8s_agent/tree/main/tools/fuyao-loadtest)：
> 压测脚本 `fuyao_loadtest.py` 与逐台分步计时 `fuyao_trace.py`（只用 Python 标准库，放在同一目录）、压测 Pod 清单 `loadtest-pod.yaml`、
> 本地假环境 `harness_fuyao.py`、单测 `tests/`。

## 1 用途

模拟 N 个人（默认 200）**同时登录**，网关为每人**建一台诊断沙箱**并进入对话页。跑完能回答这几件事：

- 多少人能进到自己的环境，从打开页面到可以对话要等多久（p50 / p90 / p99 / 最大）；
- 沙箱组满了以后，网关怎么让多出来的人排队，排队的人看到的是什么；
- 网关与平台的应答分布（成功、正在准备、人数已满、未开通、环境准备失败、超时）；
- 平台上压测工号的沙箱各状态台数随时间怎么变（运行中的峰值、建出来的速度）；
- **每台沙箱从发出请求到可以对话，时间花在哪一步**：拆成 9 步（平台建沙箱、虚拟机可连、网关发起启动、载入状态、拉知识库、
  opencode 启动……），列出每步的中位数 / p90 / 最大，点名最慢的一步和该找谁（2.4、5.6）。

不测这几样：统一认证登录页和前端代理（被跳过，见 2.2）；模型推理与诊断（不发问题）；GRMP 中间件（压测工号用的是占位令牌）。

## 2 原理

### 2.1 每个虚拟用户做三步

| 步骤 | 请求 | 说明 |
|---|---|---|
| ① 登录 | `GET /dash/api/me` | 核对网关认出的工号就是这个虚拟用户；这一步不建沙箱 |
| ② 进入环境 | `GET /`（打开对话页） | 交互请求，网关为这个人找沙箱、没有就建。网关可能在**一个请求里**把建沙箱和启动做完，所以这个请求可能阻塞几秒到几十秒；回 503 就按 `Retry-After` 重试 |
| ③ 校验 | `GET /session` | 经网关注入口令转给沙箱里的 opencode，回 200 才算成功 |

N 个虚拟用户各占一个线程，默认在同一时刻出发；`--ramp 60` 表示在 60 秒内均匀错开出发。

### 2.2 身份怎么模拟

正式使用时，统一认证（SSO）登录后由上游在请求里加身份头（默认 `X-Agent-User: <工号>`），网关凭共享密钥头 `X-Agent-Trust` 或来源网段认这个头。压测脚本直接带上这两个头访问网关，**跳过真实的登录页**。因此：

- 压测机要能直连网关 Service（集群内最方便，见 3.3）；
- 共享密钥取自网关自己的 Secret `gateway-auth` 的 `TRUST_SECRET`；网关只按网段信任（`TRUST_CIDRS`）时，压测机地址要在这个网段里；
- 压测工号用前缀加编号（默认 `loadtest-001` … `loadtest-200`），前缀必须字母开头、以 `-` 结尾，不会和真实工号撞。

### 2.3 网关的应答与脚本的处理

| 网关应答 | 含义 | 脚本怎么做 |
|---|---|---|
| 200 | 进到了自己的环境 | 进入第 ③ 步 |
| 503「正在为您准备环境」 | 沙箱在建或在启动 | 按 `Retry-After` 重试 |
| 503「当前使用人数已满」 | 沙箱组没有名额（平台把满员包成 5xx 时也是这句） | 按 `Retry-After`（默认 30 秒）重试，直到有人空出来或到达个人时限 |
| 503「您的环境尚未开通」 | 这个工号没有 Secret `grmp-token-<工号>` | 终止，记「未开通」 |
| 502 | 网关建沙箱 / 连沙箱失败 | 隔 5 秒重试，计一次错误 |
| 504 或读超时 | 前端代理或客户端超时 | 隔 5 秒重试，计一次错误（网关在后台建好后，重试会立刻成功） |
| 401 / 403 | 身份没过 | 终止，记「身份校验失败」 |

### 2.4 逐台分步计时

`run` 默认开（`fuyao_trace.py`），把每台沙箱从「发出进入请求」到「拿到 200」拆成 9 步。时间点有三个来源，都换算到压测机的时钟：

| # | 步骤 | 起 → 止 | 时间点从哪来 | 慢了找谁 |
|---|---|---|---|---|
| 1 | 请求送达 + 平台建沙箱 | 建出这台沙箱的那次请求发出 → 平台列表里出现它 | 每秒经网关 `/admin/fuyao` 采一次平台 | 网关监听队列 / 平台 |
| 2 | 平台报 Running | 出现 → 状态变成 Running | 同上 | 平台 |
| 3 | 虚拟机可连 | Running → envd（49983）`/health` 通 | 压测 Pod 每 0.5 秒探测一次 | 平台 / 宿主机 |
| 4 | 网关发起启动 | envd 可连 → 启动器开始（沙箱里写下令牌） | 压完进沙箱看文件修改时间 | 网关 |
| 5 | 申请独占 + 载入本人状态 | 写下令牌 → 本人状态载入完成 | 同上 | 状态服务 / NAS |
| 6 | 拉取知识库 | 状态载入完成 → 知识库拉取完成 | 同上 | 状态服务 / NAS |
| 7 | 拉起服务 | 知识库拉取完成 → opencode 服务启动 | 同上（systemd 单调时钟） | 沙箱内 systemd |
| 8 | opencode 启动 | opencode 服务启动 → 4096 端口有应答 | 压测 Pod 探测 | 沙箱 CPU / 宿主机 |
| 9 | 网关确认并返回 | 4096 有应答 → 压测用户拿到 200 | 压测脚本自己记 | 网关 |

- 第 3、8 步要压测 Pod 能取到沙箱地址（`GSDB_LT_FUYAO_API`，经 OpenSandbox 的「取访问地址」接口，与网关同一个）并连得上沙箱。
- 第 4–7 步要压完**进压测沙箱**取时间：经 envd 执行一段只读脚本，只看启动器留下的 4 个文件的修改时间和 opencode 服务的启动时刻，
  不读文件内容、不改任何东西，只对工号匹配压测前缀的沙箱做。不想进沙箱加 `--no-trace-exec`，第 4–7 步合并成一步。
- 缺哪个时间点，相邻两步就合并显示（如「网关发起启动 + 申请独占 + …」），不会凭空补数。沙箱时钟在启动后被校正过时，
  第 4–7 步的文件时间不可靠，自动合并，并在 `trace.csv` 的说明列写明。

## 3 跑之前

### 3.1 检查单

| 项 | 要求 | 怎么确认 |
|---|---|---|
| 运行模式 | 网关是 Fuyao 模式 | `kubectl -n gaussdb-agent get cm gateway-config -o jsonpath='{.data.RUNTIME_MODE}'` 为 `fuyao`；或运维接口 `/admin/fuyao` 能打开 |
| 网络 | 压测机能到网关 Service（`gateway.gaussdb-agent.svc:80`） | 网关的入站网络策略放行集群内各命名空间的 Pod 与 10.0.0.0/8；压测 Pod 起来后 `status` 能出结果即可 |
| Python | 3.6 及以上 | 网关镜像里是 3.12 |
| kubectl 权限 | 运维机对 `gaussdb-agent` 的 Secret 有 get / create / delete；用 `--purge-nas` 还要能 exec 状态服务 | `kubectl -n gaussdb-agent auth can-i create secrets` |
| 两个密钥 | Secret `gateway-auth` 里的 `ADMIN_TOKEN`（必需）与 `TRUST_SECRET`（按网段信任时可以没有） | 压测 Pod 直接从这个 Secret 注入，不用手抄 |
| 沙箱组名额与资源 | 见 3.2 | 平台侧查看诊断沙箱组的容量 |
| 时间窗口 | 压测会占满沙箱组名额，期间真实用户可能也要排队 | 选维护窗口；压完马上清场 |

### 3.2 资源测算

每台诊断沙箱按网关配置申请资源，默认 2 核 4 GiB（`GATEWAY_FUYAO_CPU` / `GATEWAY_FUYAO_MEMORY`）。

| 人数 | CPU（默认配置） | 内存（默认配置） |
|---|---|---|
| 50 | 100 核 | 200 GiB |
| 100 | 200 核 | 400 GiB |
| 200 | 400 核 | 800 GiB |

沙箱组的名额少于人数时，多出来的人会一直看到「当前使用人数已满」，这本身就是要观察的行为之一；只想看建沙箱的速度，就让人数不超过名额。

### 3.3 压测机放在哪

推荐在 `gaussdb-agent` 命名空间里起一个**临时压测 Pod**（清单见 [tools/fuyao-loadtest/loadtest-pod.yaml](https://github.com/sqlrush/gh_gs_k8s_agent/blob/main/tools/fuyao-loadtest/loadtest-pod.yaml)）：镜像用网关自己的镜像（自带 python3），两个密钥从 Secret `gateway-auth` 注入成环境变量，不出现在命令行和终端里。

备选：在能直连网关 Service 的节点或跳板机上跑，`--gateway http://<网关 Service 的 ClusterIP>`，两个密钥自己导入环境变量（见第 6 节）。不建议用 `kubectl port-forward`：它扛不住几百条长时间阻塞的连接。

建占位 Secret 与删 Secret 要用 kubectl，在**运维机**上做；压测与删沙箱要连网关，在**压测 Pod** 里做。

## 4 操作步骤

### 4.1 取工具

```bash
git clone --depth 1 https://github.com/sqlrush/gh_gs_k8s_agent.git
cd gh_gs_k8s_agent/tools/fuyao-loadtest
```

不通外网时，把 `fuyao_loadtest.py`、`fuyao_trace.py` 与 `loadtest-pod.yaml` 三个文件拷到运维机即可（`fuyao_trace.py` 没拷时照样能压，只是不拆分步耗时）。

### 4.2 运维机：建占位 Secret

网关为一个工号建诊断沙箱之前，要先读到这个人的 Secret `grmp-token-<工号>`，没有就回「您的环境尚未开通」。压测工号没有真令牌，先建占位的：

```bash
python3 fuyao_loadtest.py prepare --users 200 [--context <kubectl 上下文>] [--namespace gaussdb-agent]
```

```
命名空间 gaussdb-agent:要建 200 个占位 Secret grmp-token-<工号>(已有 0 个)
内容是占位令牌,只让网关放行建沙箱;压测用户真去调 GRMP 中间件会鉴权失败(本压测不涉及)
确认执行?输入 yes 继续:yes
已就绪:200 个占位 Secret(标签 gsdb-loadtest=loadtest)
```

占位 Secret 都带标签 `gsdb-loadtest=<前缀去掉末尾的 ->`。遇到同名但不是压测建的 Secret，脚本拒绝执行、不覆盖，换个 `--prefix` 再来。

### 4.3 起压测 Pod

```bash
IMG=$(kubectl -n gaussdb-agent get deploy gateway -o jsonpath='{.spec.template.spec.containers[0].image}')
sed "s#GATEWAY_IMAGE#$IMG#" loadtest-pod.yaml | kubectl apply -f -
kubectl -n gaussdb-agent wait --for=condition=Ready pod/fuyao-loadtest --timeout=120s
kubectl -n gaussdb-agent cp fuyao_loadtest.py fuyao-loadtest:/tmp/fuyao_loadtest.py
kubectl -n gaussdb-agent cp fuyao_trace.py fuyao-loadtest:/tmp/fuyao_trace.py
kubectl -n gaussdb-agent exec fuyao-loadtest -- python3 /tmp/fuyao_loadtest.py status
kubectl -n gaussdb-agent exec fuyao-loadtest -- sh -c 'echo "平台地址:${GSDB_LT_FUYAO_API:-（没取到）}"'
```

`status` 应输出「前缀 loadtest- 的沙箱:0 台」。报「GET /admin/fuyao 回 401」说明运维令牌不对；连不上说明网络策略没放行。

最后一条应打印网关用的 OpenSandbox 地址；没取到时逐台计时只记平台状态（第 1、2 步），不探测、不进沙箱。
压测 Pod 还要能连 `flux-system` 里的 OpenSandbox 与沙箱网段的 49983 / 4096 端口：本方案的网络策略只限制网关、状态服务、凭据代理，
不限制这个 Pod；现场若有命名空间级「默认拒绝出站」，要给标签 `app: gsdb-loadtest` 放开这两处。冒烟（4.4）时看汇总里的分步表有没有第 3–8 步即可确认。

### 4.4 冒烟：先压 1 个人

```bash
kubectl -n gaussdb-agent exec -it fuyao-loadtest -- python3 /tmp/fuyao_loadtest.py run --users 1
kubectl -n gaussdb-agent exec -it fuyao-loadtest -- python3 /tmp/fuyao_loadtest.py cleanup --users 1 --keep-secrets
```

`run` 会先列出压测目标、人数、信任方式、逐台计时开到哪一级，确认后开始；结果应是「成功 1」，汇总后面有 9 步的分步表。
**这一轮就是单人基线**：单台沙箱在不争抢时每一步要多久，和 200 人那轮逐步对比。冒烟用的 `loadtest-001` 要清掉再正式压，否则正式压测时这个人会复用旧沙箱、不算新建。

### 4.5 正式压测

压测要跑几分钟到十几分钟，放在 Pod 里后台跑，断开终端也不受影响：

```bash
kubectl -n gaussdb-agent exec fuyao-loadtest -- sh -c \
  'nohup python3 /tmp/fuyao_loadtest.py run --users 200 --yes --out /tmp/r200 > /tmp/r200.log 2>&1 &'
kubectl -n gaussdb-agent exec fuyao-loadtest -- tail -f /tmp/r200.log
```

想让出发时间错开（更接近上班时段陆续登录），加 `--ramp 60`。过程中每 10 秒一行进度：各阶段人数，加上平台上压测工号的沙箱各状态台数。下面是本地假环境的一轮（沙箱组容量 150、只有 195 人有令牌、个人时限 120 秒，见附录 A 右列）：

```
[   8.0s] 200 人 | 建环境 37  满员排队 45  成功 113  失败 5 | 平台:Running 150
[  18.0s] 200 人 | 满员排队 45  成功 150  失败 5 | 平台:Running 150
[  28.0s] 200 人 | 满员排队 45  成功 150  失败 5 | 平台:Running 150
……
[ 118.1s] 200 人 | 满员排队 45  成功 150  失败 5 | 平台:Running 150
```

「失败 5」是没有令牌的 5 个人（未开通），「满员排队 45」是名额外的 45 人，到个人时限后记「满员排队超时」。
开着逐台计时、取得到沙箱地址时，进度行末尾还有「探测:envd通 N  opencode通 M」。跑完打印汇总：

```
==== 压测结果:200 人,前缀 loadtest-,网关 http://127.0.0.1:18080,总耗时 124 秒 ====
结果分布:成功 150 | 满员排队超时 45 | 未开通 5
登录(/dash/api/me):p50 25.0 / p90 47.0 / p99 1030.0 / 最大 1098.0 ms(200 个样本)
进入环境(成功者,从首个请求到就绪):p50 6.8 / p90 8.8 / p99 9.6 / 最大 9.7 秒(150 个样本)
首个请求阻塞时长(网关在一个请求里建沙箱 + 启动):p50 5.8 / p90 8.6 / p99 9.5 / 最大 9.7 秒(200 个样本)
建连耗时(每人最大值):p50 1.0 / p90 1059.0 / p99 1069.0 / 最大 1072.0 ms(200 个样本)
每人请求次数:p50 1.0 / p90 5.0 / p99 5.0 / 最大 5.0 次(200 个样本)
第一台就绪 t=3.7 秒,最后一台就绪 t=9.7 秒,就绪速率约 1489.0 台/分钟
网关应答分布:503满×225, 200×150, 503未开通×5
平台台数峰值(压测工号):Running 150
```

汇总后面是逐台分步耗时（下面是附录 A 的第二轮：200 人、虚拟机建好后 1–4 秒才连得上）：

```
==== 每一步耗时(200 台;秒:中位数 / p90 / 最大;占比 = 中位数 ÷ 总耗时中位数 37.0 秒)====
 1. 请求送达 + 平台建沙箱              2.0 /    3.1 /    3.1    6%
 2. 平台报 Running               0.0 /    0.0 /    0.0    0%
 3. 虚拟机可连                     2.5 /    3.5 /    4.1    7%
 4. 网关发起启动                   27.3 /   28.6 /   29.0   74%  ← 最慢
 5. 申请独占 + 载入本人状态             0.8 /    1.1 /    1.2    2%
 6. 拉取知识库                     0.8 /    1.1 /    1.2    2%
 7. 拉起服务                      0.3 /    0.4 /    0.4    1%
 8. opencode 启动               3.8 /    5.0 /    5.6   10%
 9. 网关确认并返回                   0.0 /    0.0 /    0.0    0%
最慢的一步:网关发起启动
  - 虚拟机已经连得上,网关过了很久才调起启动器:看网关日志里有没有「启动失败」
  - 200 台在虚拟机已连得上之后还等了 25 秒以上才开始启动:网关第一次调启动器时 envd 还连不上,这次失败后要隔 RELAUNCH_GAP_S=30 秒才重试(gateway/fuyaorouter.py);网关日志里每台会有一行「…沙箱 sbx-… 启动失败:…」
```

### 4.6 取回结果

```bash
kubectl -n gaussdb-agent cp fuyao-loadtest:/tmp/r200 ./r200
kubectl -n gaussdb-agent cp fuyao-loadtest:/tmp/r200.log ./r200/run.log
```

### 4.7 清场

先在压测 Pod 里删沙箱（网关先让每台沙箱收尾回写，再删除），再回运维机删 Secret，最后删压测 Pod：

```bash
kubectl -n gaussdb-agent exec -it fuyao-loadtest -- python3 /tmp/fuyao_loadtest.py cleanup --users 200 --keep-secrets
python3 fuyao_loadtest.py cleanup --users 200 --secrets-only            # 运维机;加 --purge-nas 连 NAS 上的用户目录一起删
kubectl -n gaussdb-agent delete pod fuyao-loadtest
```

核对清干净了：

```bash
kubectl -n gaussdb-agent get secret -l gsdb-loadtest=loadtest            # 应为空
kubectl -n gaussdb-agent get secret -o name | grep -c 'pod-auth-loadtest-' # 应为 0
```

删沙箱时，没能收尾回写的沙箱网关会拒删（回 409），脚本列出这些沙箱并提示加 `--force`；还有沙箱没删掉时，脚本不往下删 Secret。cleanup 只认工号**完全匹配**「前缀 + 数字」的沙箱。

## 5 结果怎么看

### 5.1 输出文件

| 文件 | 内容 |
|---|---|
| `users.csv` | 每人一行：结果、出发时刻、登录状态与耗时、就绪耗时、就绪时刻、首个请求阻塞时长、请求次数、错误次数、最大建连耗时、校验状态、请求轨迹 `trail`、最后一次失败的说明 |
| `timeline.csv` | 每次采样一行：各阶段人数、平台上压测工号的沙箱各状态台数 |
| `summary.json` | 汇总（与终端打印的相同，便于存档对比）；`steps` 里是分步汇总，`steps.errors` 是计时过程中失败过的环节 |
| `trace.csv` | 逐台计时：每台一行，10 个时间点（`t_req` … `t_ready`，相对压测开始的秒数）、每一步的秒数、说明（如沙箱时钟被校正过） |

### 5.2 汇总各行

| 行 | 含义 | 看什么 |
|---|---|---|
| 结果分布 | 每人的最终结果（分类见 5.4） | 成功数应等于 min(人数, 沙箱组名额) |
| 登录 | `/dash/api/me` 的耗时 | 网关本身的响应能力；正常是几十毫秒 |
| 进入环境 | 成功者从第一个进入请求到就绪 | 用户从打开页面到能对话要等多久 |
| 首个请求阻塞时长 | 第一个进入请求在网关里卡了多久 | 超过 60 秒的，经前端代理访问时会遇到 504 |
| 建连耗时 | 每人所有请求里最长的一次 TCP 建连 | 出现 1 秒、3 秒的台阶，说明网关的监听队列溢出了（见 5.5） |
| 每人请求次数 | 包括重试 | 排队的人会多次重试 |
| 就绪速率 | 成功人数除以第一台到最后一台就绪的时间 | 平台加启动器建沙箱的吞吐 |
| 网关应答分布 | 所有请求的应答计数（记号见 5.3） | 503满多说明名额不够，502 多说明建沙箱或启动出了问题 |
| 平台台数峰值 | 采样到的压测工号各状态台数的最大值 | 与成功数对照 |

### 5.3 轨迹记号

| 记号 | 含义 |
|---|---|
| `200` | 进到了环境 |
| `503备` | 正在准备环境 |
| `503满` | 人数已满，在排队 |
| `503停` | 环境未在运行（交互请求一般不会出现） |
| `503未开通` | 缺 Secret `grmp-token-<工号>` |
| `502` / `504` / `500` | 网关或前端代理的错误应答 |
| `读超时` / `连接异常` | 客户端侧：请求超过 `--timeout` 没有回应 / 连接被拒绝或被重置 |
| `登录403` 等 | 第 ① 步就失败了 |

轨迹会把连续相同的记号合并，例如 `503备 > 503满×3 > 200`。

### 5.4 结果分类

| 结果 | 含义 | 常见原因与处理 |
|---|---|---|
| 成功 | 进到环境，`/session` 回 200 | — |
| 满员排队超时 | 到个人时限（`--deadline`，默认 900 秒）还在排队 | 沙箱组名额不够；扩名额或减人数 |
| 准备超时 | 到个人时限还在「正在准备」 | 建沙箱或启动器慢；看网关日志里这个工号的记录 |
| 未开通 | 缺 `grmp-token-<工号>` | 没跑 prepare，或 prepare 的人数、前缀、命名空间与 run 不一致 |
| 身份校验失败 | 401 / 403，或网关认出的工号不对 | 信任密钥不对、身份头名字不对（`--user-header` 要与网关的 `GATEWAY_USER_HEADER` 一致）、按网段信任但压测机不在网段里 |
| 环境准备失败 | 502 等错误应答次数用完（`--max-errors`，默认 5） | 平台或启动器故障；网关日志里有「分配槽位失败」「启动失败」的原文 |
| 连接失败 | 连接异常或超时次数用完 | 网络策略、网关副本重启、监听队列溢出（见 5.5） |
| 进入后接口失败 | 进到环境了，`/session` 却不是 200 | 沙箱里的 opencode 有问题；看这台沙箱的日志 |
| 其他错误 | 其余 4xx | 看 `users.csv` 的说明列 |

### 5.5 判读要点

- **成功数与名额**：成功数小于 min(人数, 名额) 时，先看结果分布里是哪一类挡住了。
- **首个请求阻塞时长**：网关在一个请求里完成「建沙箱 + 启动」，正式使用时这个请求要经过前端代理；代理超时（常见 60 秒）短于这个时长，用户会先看到 504，刷新后进入。
- **登录与建连耗时的台阶**：登录耗时成串地落在约 1、3、7、15 秒（甚至更长），是网关的 TCP 监听队列溢出，客户端在等内核重传。agent-v1.6.0 的网关用 Python `ThreadingHTTPServer`，监听队列是默认的 5，突发大量新连接时会出现（本地实测见附录 A）。正式使用时前端代理会复用连接，实际影响以现场压测为准。
- **网关多副本**：压测经网关 Service 分到两个副本上，两个副本同时为同一个人建沙箱时，网关会保留先建的那台、删掉多出来的，结果不受影响。

### 5.6 每一步怎么看

先看汇总里**占比最大**的那一步，再按下表去查。占比 = 这一步的中位数 ÷ 总耗时的中位数，各步加起来约等于 100%。

| 最慢的一步 | 说明什么 | 下一步查什么 |
|---|---|---|
| 请求送达 + 平台建沙箱 | 请求到网关就慢，或平台建沙箱的接口慢 | 建连耗时是否成串落在 1 / 3 / 7 秒（网关监听队列，5.5）；网关日志「为 … 建诊断沙箱」一行的时刻 |
| 平台报 Running / 虚拟机可连 | 平台侧：调度、虚拟机启动、网络挂接 | 请平台方查；对比单人基线（4.4），单人也慢就是平台本身，单人快说明并发下宿主机或平台排队 |
| 网关发起启动 | 虚拟机已连得上，网关迟迟没调启动器 | 网关日志 `grep 启动失败`。每台约 25–30 秒、日志里每台一行「…沙箱 sbx-… 启动失败:在沙箱(…)里执行命令失败:…」：网关第一次调启动器时虚拟机还没起来，失败后按 30 秒间隔才重试 |
| 申请独占 + 载入本人状态 / 拉取知识库 | 状态服务或 NAS 慢 | 压测时 `kubectl -n gaussdb-agent top pod` 看状态服务 CPU（单进程，接近 1000m 就是满了）；知识库大小 `du -sh /nas/kb` |
| opencode 启动 | 沙箱里 CPU 不够 | 节点 CPU（`kubectl top node`）、沙箱规格（vCPU 数）、CPU 预留是否超分过多；对比单人基线 |
| 网关确认并返回 | 网关忙 | 网关 CPU 与日志 |

判断「是不是排队」：汇总的说明里出现「越晚建的沙箱这一步越久」，表示这一步前后差得多，像一个共享资源在排队（状态服务、网关、平台接口）；
各台差不多、都慢，更像每台自身慢（规格、宿主机 CPU）。

## 6 参数一览

公共参数（各子命令都有）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--gateway` | 环境变量 `GSDB_LT_GATEWAY`，否则 `http://gateway.gaussdb-agent.svc` | 网关地址 |
| `--prefix` | `loadtest-` | 压测工号前缀，字母开头、以 `-` 结尾 |
| `--users` / `--start` | 200 / 1 | 人数与起始编号（编号至少 3 位，不足补 0） |
| `--user-header` | `X-Agent-User` | 身份头，与网关的 `GATEWAY_USER_HEADER` 一致 |
| `--insecure` | 关 | 网关地址是 https 时不校验证书 |
| `--yes` | 关 | 不再交互确认（后台跑必须加） |

`run`：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--ramp` | 0 | 在多少秒内错开出发，0 为同时 |
| `--deadline` | 900 | 每人最多等多久进到环境（秒） |
| `--timeout` | 240 | 单个请求的读超时（秒）；网关一个请求可能一直阻塞到沙箱建好 |
| `--enter-path` / `--check-path` | `/` / `/session` | 进入请求与校验请求的路径；校验路径给空串表示不校验 |
| `--retry-wait` | 按网关的 `Retry-After` | 等待时的重试间隔 |
| `--error-wait` / `--max-errors` | 5 / 5 | 出错后隔几秒重试；每人最多容忍几次错误 |
| `--poll` | 10 | 进度与平台台数的采样间隔（秒） |
| `--out` | `./fuyao-loadtest-<时间>` | 明细输出目录 |
| `--no-trace` | 关 | 不做逐台分步计时 |
| `--no-trace-exec` | 关 | 逐台计时，但压完不进沙箱取启动器时间（第 4–7 步合并） |
| `--trace-poll` | 1 | 逐台计时采平台状态的间隔（秒）；它也给进度行提供平台台数，不会多打一份 |

`prepare`、`cleanup` 的 kubectl 参数：`--kubectl`（默认 `kubectl`）、`--context`（默认当前上下文）、`--namespace`（默认 `gaussdb-agent`）。

`cleanup`：

| 参数 | 说明 |
|---|---|
| `--force` | 强删，不等收尾回写（没能回写的沙箱默认拒删） |
| `--concurrency` | 同时删几台，默认 8 |
| `--keep-secrets` | 只删沙箱，不删 Secret（压测 Pod 里没有 kubectl 时用，或下一轮还要用） |
| `--secrets-only` | 不连网关，只删占位 Secret 与网关生成的 `pod-auth-<工号>`（沙箱已在别处删完后，在运维机上用） |
| `--purge-nas` | 同时删 NAS 上压测工号的用户目录（经 `kubectl exec` 状态服务，`--statesvc` 默认 `deploy/statesvc`，`--nas-root` 默认 `/nas`） |

`status`：`--list` 逐台列出沙箱。

环境变量（只从环境变量读，不进命令行、不打印）：

| 变量 | 取值 | 谁要 |
|---|---|---|
| `GSDB_LT_TRUST_SECRET` | Secret `gateway-auth` 的 `TRUST_SECRET` | run（网关只按网段信任时可不设） |
| `GSDB_LT_ADMIN_TOKEN` | Secret `gateway-auth` 的 `ADMIN_TOKEN` | status、cleanup 必需；run 用它采样平台台数、逐台计时（不设就都不做） |
| `GSDB_LT_FUYAO_API` | ConfigMap `gateway-config` 的 `FUYAO_API`（OpenSandbox 地址） | run 的逐台计时：取沙箱地址、探测、进沙箱（不设只记平台状态） |
| `GSDB_LT_FUYAO_API_KEY` | Secret `fuyao-api` 的 `API_KEY` | 平台开了认证时 |
| `GSDB_LT_GATEWAY` | 网关地址 | 可选，等同 `--gateway` |

不用压测 Pod、在节点上跑时，这样导入（不会回显）：

```bash
export GSDB_LT_ADMIN_TOKEN=$(kubectl -n gaussdb-agent get secret gateway-auth -o jsonpath='{.data.ADMIN_TOKEN}' | base64 -d)
export GSDB_LT_TRUST_SECRET=$(kubectl -n gaussdb-agent get secret gateway-auth -o jsonpath='{.data.TRUST_SECRET}' | base64 -d)
```

## 7 注意事项

- 每个虚拟用户都会**真的建一台沙箱**，占沙箱组名额和平台资源；压完马上清场（4.7）。
- 压测期间沙箱组被占满，真实用户登录也会看到「当前使用人数已满」；选维护窗口。
- 压测工号会出现在资源大盘的请求计数与沙箱台数里；NAS 上会留下 `users/loadtest-*` 目录（清场时加 `--purge-nas` 才删）。
- 跑之前确认没有同前缀的遗留沙箱（`run` 会提示），否则这些人复用旧沙箱，测不到建沙箱。
- 占位令牌只用于让网关放行建沙箱；压测工号在对话里调中间件会鉴权失败，本压测也不发问题。
- 脚本每个请求新开一条连接（模拟浏览器首次打开），不复用连接；结果反映的是网关与平台在突发登录下的表现，不含前端代理。
- 逐台计时每秒调一次网关的 `/admin/fuyao`（网关每次列一遍平台）、每台沙箱每 0.5 秒探测一次 envd 与 opencode 端口，直到通为止；
  压完对每台压测沙箱经 envd 执行一次只读脚本（16 台并发）。对网关和沙箱的额外压力很小；要排除它的影响，加 `--no-trace` 对照一轮。

## 8 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `status` 报「GET /admin/fuyao 回 401」 | 运维令牌不对 | 核对 `gateway-auth` 的 `ADMIN_TOKEN` |
| `status` 报「不是 Fuyao 模式」 | 网关是按需或固定池化模式 | 本工具只适用于 Fuyao 模式 |
| 全部「身份校验失败」 | 信任密钥或身份头不对 | 见 5.4 |
| 全部「未开通」 | 没跑 prepare，或前缀、人数、命名空间不一致 | 用同样的 `--prefix --users --namespace` 重跑 prepare |
| 大量「环境准备失败」 | 平台建沙箱或启动器失败 | 看网关日志；`status --list` 看沙箱状态 |
| 「连接失败」或登录耗时出现秒级台阶 | 网关监听队列溢出、网络策略、网关重启 | 见 5.5；`kubectl -n gaussdb-agent get pod -l app=agent-gateway` 看重启次数 |
| 提示 Too many open files | 压测机文件句柄上限太低 | 脚本会尝试自动调高；不行就先 `ulimit -n 4096` |
| cleanup 回 409 | 沙箱没能收尾回写，网关拒删 | 确认不需要保留后加 `--force` |
| prepare 报「已存在且不是压测建的」 | 撞了同名 Secret | 换一个 `--prefix` |

## 附录 A 本地验证（不需要集群）

`harness_fuyao.py` 用本仓库的真网关代码（Fuyao 模式的 HTTP 层、路由器、清扫器），加上测试替身：假 OpenSandbox 平台（容量可设）、假 envd（启动器按设定耗时成功）、内存里的 K8s、假 opencode。可以在一台机器上把压测脚本完整跑一遍：

```bash
export GSDB_LT_TRUST_SECRET=<随便 16 位以上> GSDB_LT_ADMIN_TOKEN=<随便 16 位以上>
python3 tools/fuyao-loadtest/harness_fuyao.py --port 18080 --capacity 150 --grmp-users 195 &
python3 tools/fuyao-loadtest/fuyao_loadtest.py run --gateway http://127.0.0.1:18080 --users 200 --deadline 120 --yes
python3 tools/fuyao-loadtest/fuyao_loadtest.py cleanup --gateway http://127.0.0.1:18080 --users 200 --keep-secrets --yes
```

单测（含一轮 10 人的端到端）：`python3 -m pytest tools/fuyao-loadtest -q`。

2026-12-06 在 Linux 上的实测：沙箱组容量 150，只给 195 人预置令牌，平台建沙箱 0.5–2 秒、启动器 3–8 秒，个人时限 120 秒。右列是对照实验：只把网关的监听队列调到 128，其余不变。

| 项 | 网关原样（监听队列 5） | 对照：监听队列 128 |
|---|---|---|
| 结果 | 成功 150 / 满员排队超时 45 / 未开通 5 | 同左 |
| 登录 p50 / p90 / p99 / 最大 | 1.5 秒 / 15.4 秒 / 107.5 秒 / 107.5 秒 | 25 毫秒 / 47 毫秒 / 1.0 秒 / 1.1 秒 |
| 进入环境 p50 / p90 / 最大 | 7.4 / 9.2 / 12.4 秒 | 6.8 / 8.8 / 9.7 秒 |
| 首个请求阻塞最大 | 28.3 秒 | 9.7 秒 |
| 内核 ListenOverflows | 1119 | 64 |

监听队列溢出时，Linux 丢弃连接、靠重传补上（耗时呈 1 / 3 / 7 / 15 / 55 / 107 秒的台阶）；macOS 则直接重置连接（脚本记「连接异常」）。

### A.1 逐台分步计时的本地验证（2026-12-08）

`harness_fuyao.py --loopback-vms`（仅 Linux）把沙箱地址换成 `127.0.9.x`，并在 49983 / 4096 起假的 envd 与 opencode：
envd 在虚拟机「开机」后才通，进沙箱取到的是启动器各步的真实时刻；`--boot-delay` 设虚拟机建好后多久才连得上 envd。
启动器 3–8 秒（按 15% 载入状态、15% 拉知识库、5% 拉起服务、65% opencode 启动拆开），平台建沙箱 0.5–2 秒，200 人，网关监听队列调到 128：

```bash
python3 tools/fuyao-loadtest/harness_fuyao.py --port 18080 --capacity 250 --grmp-users 200 \
    --boot-delay 1,4 --launch-delay 3,8 --loopback-vms --gateway-backlog 128 &      # READY 行末尾给出平台地址
export GSDB_LT_FUYAO_API=<READY 行里的平台地址>
python3 tools/fuyao-loadtest/fuyao_loadtest.py run --gateway http://127.0.0.1:18080 --users 200 --deadline 200 --yes
```

| 项 | 虚拟机建好后 1–4 秒才连得上 | 对照：建好马上连得上 |
|---|---|---|
| 结果 / 总耗时 | 成功 200 / 41 秒 | 成功 200 / 11 秒 |
| 进入环境中位数 | 37.0 秒 | 7.2 秒 |
| 最慢的一步 | 网关发起启动：中位数 27.3 秒（74%） | opencode 启动：中位数 3.9 秒（54%） |
| 网关日志「启动失败」 | 每台一行（「连不上 127.0.9.x」） | 0 |

用的是本仓库的真网关代码：网关建好沙箱后马上调启动器，虚拟机这时还连不上 envd 就失败；之后要隔 `RELAUNCH_GAP_S`（30 秒，
`gateway/fuyaorouter.py`）才再调一次。所以**虚拟机只要晚 1–4 秒才连得上，每台就多等约 30 秒**。现场是否如此，看逐台计时第 4 步
与网关日志里的「启动失败」即可确认。

同一组参数不调监听队列（保持 5）时，本地还有 52 人登录被重置（`Connection reset by peer`）：本地网关、假平台与假虚拟机挤在
同一个 Python 进程里，放大了监听队列溢出，所以本地验证分步计时时把监听队列调大，排除这个干扰。
