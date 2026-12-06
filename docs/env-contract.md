# 后端镜像的环境契约（给平台）

镜像：`gaussdb-agent-runtime`（每用户一个 Pod）、`gaussdb-agent-kb-import`（知识库管理员）。两者的接口相同，差异见末尾。

## 环境变量

| 变量 | 必填 | 值 | 来源 | 说明 |
|---|---|---|---|---|
| `GSDB_USER_ID` | 是 | 工号 | 平台 | 写进 findings 信封与 health 报告的「执行人」；配了 `GRMP_USER_ID_*` 时也是发给中间件的那个工号（**同一个来源**，两处取值不一致比不传更糟） |
| `POD_NAME` | 建议 | Pod 名 | downward API `metadata.name` | `.owner` 独占标记里的持有者；缺省用 `hostname` |
| `GRMP_API_HOST` | runtime 是 | 中间件主机名或 IP | ConfigMap | 每次启动重新渲染进 `config.yaml`，改地址重建 Pod 即生效 |
| `GRMP_API_PORT` | 否 | 默认 `8080` | ConfigMap | |
| `GRMP_PATH_PREFIX` | runtime 是 | 中间件接口路径前缀（中间件团队提供，以 `/` 开头、只写路径），技能请求 `<前缀>/common-operations` 与 `<前缀>/common-operations/invoke` | ConfigMap | 2026-10-26 起由部署配置，代码里没有默认值；没配时登录数据库与凭据代理都直接报「GRMP_PATH_PREFIX 没配」，不猜 |
| `GRMP_AUTH_TOKEN` | runtime 是 | 本人令牌 | Secret，按人 | **只注入凭据代理容器 `credproxy`**（2026-10-23，见下文「凭据代理」），opencode 容器里没有；镜像与 NAS 都不落盘 |
| `GRMP_APPKEY` | 中间件开了签名校验时是 | 与中间件约定的应用名（整个智能体一个） | ConfigMap | 2026-09-18 中间件加固：请求头再带 Appkey / Timestamp / Signature；为空 = 不签名 |
| `GRMP_SIGN_MODE` | 否 | `full`（默认，三个头）/ `headers-only`（只 Appkey + Timestamp） | ConfigMap | 2026-09-20 客户过渡期：密钥审批未下来，先只加 Appkey 与 Timestamp。`headers-only` 时不读私钥。**拿不到私钥不会自动降级**——降级必须显式配置，否则生产上 Secret 挂载失败会悄悄变成不签名 |
| `GRMP_SM2_PRIVATE_KEY` | `GRMP_APPKEY` 非空且 `GRMP_SIGN_MODE=full` 时是 | 该 Appkey 的 SM2 私钥（64 位 hex 或 PEM），客户签发 | Secret `grmp-sm2`，全体 runtime 共用，**只注入 `credproxy` 容器** | 模板里 `optional: true`；该配而拿不到时代理启动日志写明，每个中间件请求都报「中间件签名配置有误」并提示可改用 `headers-only`（模型照常可用）。kb-import 不需要 |
| `GRMP_SIGN_USER_ID` / `GRMP_SIGN_TIMESTAMP` / `GRMP_SIGN_FORMAT` / `GRMP_SIGN_ENCODING` / `GRMP_SIGN_PAYLOAD` | 否 | 签名旋钮：userId（默认国标 `1234567812345678`，OpenSSL 默认是空串）、`ms`/`s`、`raw`/`der`、`hex`/`base64`、原文模板（默认 `{path}+{timestamp}`） | ConfigMap | 按中间件口径填；值不认识时建连接即报错 |
| `GRMP_USER_ID_HEADER` / `GRMP_USER_ID_PARAM` | 中间件要收工号时填其一 | 请求头名（如 `X-User-Id`）/ 报文顶层键名（如 `userId`） | ConfigMap | 2026-09-20 客户确认要显式收调用人工号，但字段名与位置未给，故两处都做成开关。值取自 `GSDB_USER_ID`。两个都为空 = 不发工号（行为与加此特性前一致）。**填了字段名而 `GSDB_USER_ID` 为空时建连接即报错，绝不发空工号** |
| `MODEL_BASE_URL` | 是 | 模型服务的 OpenAI 兼容地址（含 `/v1`） | ConfigMap | |
| `MODEL_API_KEY` | 是 | 模型服务密钥 | Secret `model-api`，**只注入 `credproxy` 容器** | 不再写进 `opencode.json`：那里的 `apiKey` 是占位 `credproxy`，`baseURL` 是 `MODEL_PROXY_URL`，真 Key 由代理在转发时加上 |
| `MODEL_ID` | 是 | 模型 id | ConfigMap | opencode 默认模型 = `<MODEL_PROVIDER_NAME>/<MODEL_ID>` |
| `MODEL_PROVIDER_NAME` | 否 | 默认 `model-service` | ConfigMap | 显式名称优先。标准单容器中继直接连接官方 DeepSeek Flash 时，可从 HTTPS 上游识别 `deepseek`。已提供外部 `MODEL_PROXY_URL` 的平台可显式传入该公开名称。 |
| `MODEL_INPUT_MODALITIES` | 要看图时是 | 模型能接收的输入，逗号分隔：`text,image`（可选项 `text` / `image` / `audio` / `video` / `pdf`，`text` 自动带上） | ConfigMap | 不设 = 纯文本：opencode 的 read 不把图片交给模型，报「this model does not support image input」——知识库导入读照片 / 截图要设 `text,image`。只在模型服务确实支持图片时设；写了不认识的项 Pod 启动即失败并列出可选项 |
| `KB_CLIP_ORIGINS` | 要用网页剪藏时是 | 允许剪藏的内网网站，`协议://主机[:端口]`，逗号分隔 | ConfigMap（agent-config） | 空 = 关闭剪藏。网关（映射成 `GATEWAY_KB_CLIP_ORIGINS`，剪藏页只收这些网站交来的内容）与导入容器（`kb.py clip status`）读同一份；格式写错网关拒绝启动并指出哪一项 |
| `KB_CLIP_MAX_MB` | 否 | 单次剪藏（网页 + 页内图片）总大小上限，默认 `30`，最大 `45` | ConfigMap（agent-config） | 网关映射成 `GATEWAY_KB_CLIP_MAX_MB`；导入容器的剪藏接收按同一个数校验 |
| `KB_CLIP_RECEIVER` | 模板内置 | 导入容器 `1` | 模板 | entrypoint 据此在 4095 拉起剪藏接收（`podctl serve-clip`，`docker/clipd.py`）；诊断容器没有这个端口。v1.5.6 起同一个端口还收界面上传（与剪藏开没开无关） |
| `KB_UPLOAD_MAX_MB` | 否 | 界面上传单个文件的上限，默认 `512`，范围 1–4096 | ConfigMap（agent-config，可不配） | 导入环境的上传接收（`docker/kbupload.py`）按它校验；写完磁盘还要剩 1 GB |
| `GSDB_KB_UPLOAD_PAGE` | 模板内置 / 网关下发 | 导入环境 `/kb-import/upload` | 模板（K8s）、网关（Fuyao） | 有它 `kb.py health` 才在「收件目录」下写出「上传入口」；只装技能包、没有网关的环境不设 |
| `GSDB_KB_SYNC_REQUEST` | 启动器设置 | 鲲鹏沙箱（Fuyao）里 `/data/.kb-sync-now` | 沙箱启动器 | `kb.py sync-now` 写这个请求文件，后台同步下一拍（5 秒内）马上同步一轮；只认「立即同步一次」，不读内容、不跟随链接。K8s 部署没有这一项 |
| `GSDB_KB_SYNC_STATUS` | 启动器设置 | 鲲鹏沙箱（Fuyao）里 `/run/gsdb-status/kb-sync.json` | 沙箱启动器 | 知识库同步的状态文件（root 写、agent 只读）；`kb.py health` 与大盘知识库页据此显示发布 / 同步状态。K8s 部署没有这一项 |
| `MODEL_PROXY_URL` | 模板内置 | `http://127.0.0.1:4099/model` | 模板 | opencode 经它访问模型（凭据代理）。不设时退回旧做法：`MODEL_BASE_URL` + `MODEL_API_KEY` 直接写进 `opencode.json`（只给不用 K8s 的单机演示） |
| `GRMP_PROXY_SOCKET` | 模板内置 | `/run/credproxy/credproxy.sock` | 模板 | 技能脚本经这个套接字调中间件，不再要求本容器有 `GRMP_AUTH_TOKEN` |
| `AGENT_ROLE` | 镜像内置 | runtime 镜像 `runtime`（默认）/ kb-import 镜像 `kb-import` | 镜像 | 决定 opencode 的工具权限（见下文「工具权限」）。平台不要覆盖 |
| `OPENCODE_SERVER_PASSWORD` | 建议 | 本 Pod 随机口令 | 网关生成 | opencode 自带的 HTTP 基本认证；配套 `OPENCODE_SERVER_USERNAME`（默认 `opencode`） |
| `OPENCODE_PORT` | 否 | 默认 `4096` | — | |
| `NAS_ME` / `NAS_KB` | 否 | 默认 `/nas/me`、`/nas/kb` | — | 挂载点变了才需要改 |
| `GSDB_KB_INBOX` | kb-import 内置 | `/nas/kb/inbox/uploads` | 镜像 | 用户上传待导入文件的收件目录 |

entrypoint 自己设置、平台**不要**覆盖的：`XDG_DATA_HOME=$NAS_ME/xdg-data`、`XDG_STATE_HOME=$NAS_ME/xdg-state`、`XDG_CONFIG_HOME=/data/config`（启动时从镜像 `/opt/agent/config` 复制，因为 opencode 加载配置要往这里写 `.gitignore`）、`XDG_CACHE_HOME=/data/cache`（同理，从 `/opt/agent/cache` 复制）、`GSDB_HOME=$NAS_ME/gdaa`、`GSDB_KB_DIR=$NAS_KB`、`HOME=/data/home`、`OPENCODE_CONFIG=/data/oc/opencode.json`。

## 挂载

| 容器路径 | 来源 | 权限 | 内容 |
|---|---|---|---|
| `/nas/me` | NAS PVC，`subPath: users/<工号>`（kb-import 用 `admins/<工号>`） | 读写 | `xdg-data/opencode/opencode.db`（会话、对话、压缩摘要）、`xdg-state/`、`workspace/`（上传文件、报告）、`gdaa/`（登录会话、每次启动重生成的 `config.yaml`）、`backup/`（退出备份，3 份）、`.owner` |
| `/nas/kb` | NAS PVC，`subPath: kb` | runtime **只读**；kb-import 读写 | 知识库文件；`inbox/uploads/` 是管理员上传待导入文件的收件目录（经网关的上传页写入） |

**知识库管理员上传待导入的文件（v1.5.6）**：网关的上传页 `/kb-import/upload`（导入环境对话页右下角有「上传文件」按钮）把文件
分片转给本人导入环境的 4095（`docker/clipd.py` → `docker/kbupload.py`），由导入环境以 uid 1000 写进 `$GSDB_KB_INBOX`。
K8s 模式下收件目录就在 NAS 上；Fuyao 模式下在沙箱本地盘（`/data/kb/inbox/uploads`），随沙箱的知识库发布回 NAS。
平台**不必**再自己往 NAS 的 `kb/inbox/uploads/` 写文件（Fuyao 沙箱里的知识库是本地副本，平台写进 NAS 的进不去）。
opencode 对话框里的「+」只是给消息附图片 / PDF，不落盘。普通用户的上传目录 `users/<工号>/workspace/uploads/` 不变（镜像不提供接口）。
| `/data` | emptyDir | 读写 | 渲染出的配置、`HOME`、`env.sh`；随 Pod 消失 |

NAS 目录对 uid 1000 可写（镜像以 `agent`，uid 1000 运行）。NFS 要求见 spec §4：`nfsvers=4.1`、`hard`、`local_lock=all`。

## 端口与探针

- 容器端口 `4096`（HTTP，`opencode serve`）。
- 就绪 / 存活：`GET /global/health` → `{"healthy":true,"version":"1.18.27"}`。镜像自带 `HEALTHCHECK` 用同一路径。

## 停机

`terminationGracePeriodSeconds: 60`。收到 SIGTERM 后 entrypoint 依次：等 opencode 退出 → `PRAGMA wal_checkpoint(TRUNCATE)` → 复制 `opencode.db` 到 `backup/`（保留 3 份）→ 删 `.owner`。网关先摘流量再删 Pod（`preStop: sleep 5`）。

## 启动时发生什么（日志里能看到）

1. 建目录；渲染 `/data/oc/opencode.json` 与 `$GSDB_HOME/config.yaml`（配置不是状态，每次重生成）。
2. `.owner` 独占：另一个 Pod 90 秒内刷新过标记 → 最多等 55 秒 → 仍被占则退出 1，不打开 db。
3. `opencode.db` 完整性自检：损坏 → 改名留证 → 从 `backup/` 最新一份恢复；没有备份 → 空库启动。每种情况都写日志，不静默。
4. 删 7 天前的 `log/*.log`。
5. 首次启动把 `/nas/me/workspace` 初始化成 git 仓库（空提交），opencode 以此识别「项目」，Web 界面按项目列会话。
6. `opencode serve --hostname 0.0.0.0 --port 4096`，工作目录 `/nas/me/workspace`。`serve` 自带 Web 界面（`/`）与 HTTP API（`/doc` 是 OpenAPI）。

## 凭据代理（2026-10-23）

opencode 容器里跑的是会执行命令的模型。凭据放在它的环境变量里，`env` 一下就能看到；以前挡在前面的只有提示词。
现在中间件令牌、SM2 私钥、模型 Key 都只注入同一个 Pod 里的第二个容器 `credproxy`（同一个镜像，`podctl serve-credproxy`，只跑我方代码）：

```
技能脚本 ──/run/credproxy/credproxy.sock──▶ credproxy ──加 auth、Appkey / Timestamp / Signature、本人工号──▶ 中间件
opencode ──http://127.0.0.1:4099/model───▶ credproxy ──加 Authorization: Bearer <模型 Key>──────────────▶ 模型服务
```

- **只往自己配置的地方转发**：中间件地址取 `credproxy` 容器自己的 `GRMP_API_HOST` / `GRMP_API_PORT`（可选 `GRMP_API_SCHEME`），模型取 `MODEL_BASE_URL`；
  请求里的 Host 一概不认，也不走环境变量里的 HTTP 代理。中间件只转发诊断接口那两个路径。
- **工号按本 Pod 的人强制写入**（`GRMP_USER_ID_*` 配了的位置），请求里自带的工号会被覆盖。
- 两个容器之间只共享一个 1 MiB 的 emptyDir（放套接字，opencode 容器只读挂载）；`credproxy` 不挂 NAS、不挂 `/data`，没有对外端口。
- 模型直接连代理能做的，也只是「以本人身份调白名单接口」「用模型」，与它经技能、经 opencode 本来就能做的一样，只是拿不到凭据本身。

固定池化下代理在管家容器里，每个槽位一个套接字，见 `docs/固定池化手册.md`。

## 工具权限（2026-10-23）

技能包 AGENTS.md 开头的 permission 是作为提示词装进去的，opencode 不执行。现在由 `podctl` 渲染进 `opencode.json`（opencode 真正执行的那份）：

| 工具 | runtime | kb-import |
|---|---|---|
| `edit`（含 write） | 拒绝 | 放行（`gaussdb-kb-init` 用 write 写 `draft/NNN.json`；只有知识库管理员进得来） |
| `webfetch` / `websearch` | 拒绝 | 拒绝 |
| `skill` | 只放行 `gaussdb-*` | 同左 |
| `read` / `glob` / `grep` / `list` | 放行（`/nas/kb` 在项目目录之外，`external_directory` 也放行） | 同左 |
| `bash` | 先全拒；放行 `python3` / `python` 执行技能目录 `gaussdb-*` 下的脚本，以及 `cat` `grep` `head` `tail` `ls` `wc` `sort` `uniq` `cut` `date` `echo` `pwd` `ps` `df` `du` `free` `find` `cd` `stat` `file` `tree` `realpath` `basename` `dirname` `which` `diff` `true`；拒掉重定向，但放行的命令可以带无害结尾（`2>/dev/null`、`2>&1`、`>/dev/null`）；最后再拒：两个以上 `>`（借安全结尾夹带写文件）、跳出技能目录（`/../../`）、`/proc/`、`environ`、`find` 的 `-exec` / `-delete` / `-fprint` 等、`env` / `printenv` / `set`（`export` / `declare` 也写了规则，但 opencode 不核对，见下）；技能脚本接加引号的 heredoc 时正文里的 `>` 放行（见下） | 同左 |

opencode 的 bash 规则是「最后一条匹配的生效」，管道、`&&`、`$()` 里的每条命令分别核对，重定向（`>`、`<`、heredoc）算在命令里。
这一层是纵深防御：凭据本来就不在这个容器里。实测（`scripts/check-opencode-permissions.py`，真 opencode + 按脚本发工具调用的假模型）这几点要知道：

- **`export`、`declare -p` 这类声明命令 opencode 不核对**（它只给语法树里的「命令」节点生成匹配项），能打印本进程的环境。
  所以环境里不放凭据：剩下的只有本人的对话口令、报告令牌这类本来就是他自己的东西。
- **无害的重定向结尾只给放行过的命令补**（2026-10-24 起）：模型几乎每条命令都爱加 `2>/dev/null` / `2>&1`，
  一律拒掉时会白撞一次（测试环境导入工单时连撞三次）。规则是通配符，不能写成「任何命令 + 安全结尾」
  （那等于放行 `curl … 2>/dev/null`），而是每条放行的命令各补几种结尾；一条命令里有两个以上 `>` 一律拒
  （`cat > x.py 2>/dev/null`）；读 `/proc`、环境变量带了安全结尾照样拒。
- **技能脚本接 heredoc**（2026-12-01 起）：opencode 拿去匹配的是整条带重定向的语句，heredoc 正文也在里面，
  正文里的 `>`、`>=`、`<>`、`->` 原来会撞上「拒掉重定向」，模型只好把条件改写。现在 `python3` 执行技能脚本、
  标记加引号（`<<'SQL'` / `<<'JSON'` / `<<'EOF'`，bash 不展开正文）且在命令行末尾（后面只许跟 `2>&1` / `2>/dev/null`）时，
  正文任意。命令行上（标记前或标记后）有写文件的重定向、跳出技能目录、`/proc`、`environ` 照样拒；heredoc 之后另起一行、
  管道、`&&`、`$()` 里的命令 opencode 单独核对；不加引号的标记（会展开 `$(...)`）与别的程序接 heredoc（`python3 -`、`bash`）不放行。
- **被拒时 opencode 把整套 bash 规则（约 390 条、3 万多字符）原样写进给模型的报错**：模型每撞一次规则就多吃约 8k token，
  上下文设得小时尤其明显。

## 镜像里没有的东西

令牌、密钥、客户地址、`auth.json`、任何会话数据。`share` 在渲染的配置里固定为 `disabled`。

**关闭 opencode 运行时联网安装插件依赖**（v1.5.7 起）：镜像 ENV 带 `npm_config_offline=true`、`npm_config_audit=false`
（另有 `npm_config_fund=false`、`npm_config_update_notifier=false`），鲲鹏沙箱由启动器补给 systemd 服务。opencode 每次启动时
原本会在后台从 npm 仓库下载并安装插件依赖，能连上仓库时内存明显冲高、对话短暂无响应。npm 仓库走 443：模型服务在公网、
出站策略因此放行 443 到公网（`0.0.0.0/0` 或按域名放行），或 Pod 配了出公网的代理时，就能连上，网络策略挡不住，所以以镜像里的
这几个变量为准。我们只用镜像里自带的本地插件（不依赖任何 npm 包，见下节），只用本地缓存、不联网，日志里每次启动会有一条
`background dependency install failed`，属正常。平台不要覆盖这几个变量。

## opencode 的行为调整与镜像核对（升级 opencode 时必须跑）

**答完后的压缩不再自动续跑**（v1.5.9 起）：opencode 每一步结束都判一次上下文是否过了压缩阈值（上下文上限减输出上限），
最终回答那一步也判；过了就把较早的对话压缩成摘要，原本还会再插一条英文的「Continue if you have next steps…」自动续跑一轮 ——
模型已经答完时，这一轮要么多跑工具，要么反问「接下来要做什么」，像是在等人回答。opencode 没有单独关续跑的配置项
（`compaction.auto=false` 会连压缩一起关掉），所以镜像里带一个本地插件 `/opt/agent/opencode-plugins/no-autocontinue.js`
（归 root、只读，不依赖 npm），渲染进 `opencode.json` 的 `plugin`：只在「压缩前最后一条是已经答完的回答」时不续跑；回答到一半
时触发的压缩、用户刚提的新问题照常续跑；模型服务报「输入超长」后的重试不受影响。压缩本身照常，长会话靠它。

opencode 的文件日志（`opencode.log`）里能看出插件是否生效，搜 `gsdb-no-autocontinue`：每次启动一行 `loaded`；拦下一次答完后的
续跑记 `skip`，照常续跑记 `keep`，插件出错记 `error`（出错时按 opencode 原来的做法续跑）。**启动后没有 `loaded` 就是插件没加载**
—— opencode 加载插件失败时不在文件日志里留痕。

这几项都依赖 opencode 1.18.27 的内部行为（插件钩子名带 experimental），**换 opencode 版本时下面三个核对脚本都要对新镜像跑一遍**，
镜像构建后的发版自检也跑。三个都在镜像里起真的 opencode，不调真模型、不花钱：

| 脚本 | 核对什么 |
|---|---|
| `scripts/check-opencode-permissions.py --image <镜像>` | 命令行与工具权限（见上文「工具权限」） |
| `scripts/check-opencode-npm-offline.py --image <镜像>` | 运行时不联网安装插件依赖（上一节） |
| `scripts/check-opencode-autocontinue.py --image <镜像>` | 答完后压缩不续跑、回答中途压缩照常续跑并答完、压缩后追问正常、插件归 root 且已加载 |

## 两个镜像的差异

| | runtime | kb-import |
|---|---|---|
| skills | 16 个诊断 skill + `gaussdb-kb`（查询） | `gaussdb-kb` + `gaussdb-kb-import` + `gaussdb-kb-init`（入库前标准化） |
| `/nas/kb` | 只读 | 读写 |
| `GRMP_API_HOST` / `GRMP_AUTH_TOKEN` | 必填 | 不需要（给个占位值即可，不接触数据库；`credproxy` 容器里 `GRMP_API_HOST` 置空，只代理模型） |
| `AGENT_ROLE`（工具权限） | `runtime`：不能编辑文件 | `kb-import`：可以编辑文件（写草稿） |
| 出站网络 | 中间件、模型服务、DNS | 模型服务、DNS |
| 谁能拿到 | 所有用户 | 知识库管理员 |
