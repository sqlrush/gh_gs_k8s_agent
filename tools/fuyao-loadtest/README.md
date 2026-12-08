# tools/fuyao-loadtest —— Fuyao 模式压测

模拟 N 个人（默认 200）同时登录，网关为每人建一台诊断沙箱并进入对话页；记录每人的耗时、请求轨迹与结果，以及平台上沙箱各状态台数随时间的变化。
每台沙箱从发出请求到可以对话拆成 9 步分别计时，压完列出每步的中位数 / p90 / 最大并点名最慢的一步。

**用法、在集群里起压测 Pod 的做法与结果判读见《[Fuyao压测手册](../../docs/Fuyao压测手册.md)》（[在线查看](https://sqlrush.github.io/gh_gs_k8s_agent/fuyao-loadtest/)）。**

| 文件 | 用途 |
|---|---|
| `fuyao_loadtest.py` | 压测脚本，只用 Python 标准库（3.6+）。子命令 `prepare` / `run` / `status` / `cleanup` |
| `fuyao_trace.py` | 逐台分步计时（`run` 自动加载）：采平台状态、探测 envd / opencode、压完进沙箱只读取启动器各步时刻。和压测脚本放同一目录；没拷时照样能压，只是不分步 |
| `loadtest-pod.yaml` | 在 `gaussdb-agent` 命名空间里起临时压测 Pod 的清单（网关镜像，密钥从 Secret `gateway-auth` 注入） |
| `harness_fuyao.py` | 本地假环境：本仓库的真网关代码加测试替身（平台、envd、K8s、opencode），不需要集群就能把压测脚本完整跑一遍；`--loopback-vms`（仅 Linux）再起假虚拟机，逐台计时的 9 步都能跑出来 |
| `tests/` | 单测与一轮 10 人的端到端：`python3 -m pytest tools/fuyao-loadtest -q` |

```bash
python3 fuyao_loadtest.py prepare --users 200                    # 运维机:建占位 Secret grmp-token-loadtest-001..200
python3 fuyao_loadtest.py run --users 200                        # 压测 Pod 里:200 人同时登录并建沙箱
python3 fuyao_loadtest.py status --list                          # 看压测工号的沙箱
python3 fuyao_loadtest.py cleanup --users 200 --keep-secrets     # 压测 Pod 里:删沙箱
python3 fuyao_loadtest.py cleanup --users 200 --secrets-only     # 运维机:删 Secret
```

两个密钥只从环境变量读：`GSDB_LT_TRUST_SECRET`（网关的 `TRUST_SECRET`）、`GSDB_LT_ADMIN_TOKEN`（网关的 `ADMIN_TOKEN`）。
逐台计时另读 `GSDB_LT_FUYAO_API`（网关的 `FUYAO_API`）与可选的 `GSDB_LT_FUYAO_API_KEY`，`loadtest-pod.yaml` 已注入；结果在 `trace.csv` 与 `summary.json` 的 `steps`。
