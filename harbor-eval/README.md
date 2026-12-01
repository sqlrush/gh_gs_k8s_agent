# DB Agent Harbor Evaluation Platform (`db-agent-harbor-eval`)

面向数据库智能体（GaussDB / PostgreSQL 等）的 **Harbor 隔离容器评测框架**。

> **协同开发设计原则**：本仓库沉淀通用的**评测执行引擎（`engine/`）、后端 REST API（`web/server.py`）、真库故障注入工具（`tools/`）与通用示例题库（`examples/bank/`）**。各环境私有改版 UI 与私有题库均通过外部 Volume 挂载解耦，确保外网协同迭代引擎与内网定制 UI 互不冲突。

---

## 一、核心架构（4 层解耦）

```text
Web / 定制 UI（可外部挂载覆盖 /app/web/static）
        │  REST API（见 docs/API_CONTRACT.md）
        ▼
web/server.py（轻量 HTTP API 服务）
        │
        ▼
engine/（核心考务与评测引擎）
  ├── bank_store.py      # YAML 题库 + 快照管理 → 编译为 Harbor 标准任务目录
  ├── exam_executor.py   # DooD 宿主机路径自动映射 + 逐题拉起隔离 Docker 考生容器
  └── harbor_adapter.py  # 镜像 Tag 扫描 + grade.py 自动判卷器（红线否决 + 硬事实锚点 + 裁判模型）
        │
        ▼
Docker 隔离考场容器（opencode run --format json → /logs/agent + /workspace/answer.md → /logs/verifier/reward.json）
```

详细机制说明见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，前后端接口契约见 [docs/API_CONTRACT.md](docs/API_CONTRACT.md)。

---

## 二、快速启动（本地 / 协同开发）

### 1. 复制环境变量配置
```bash
cp .env.example .env
# 按需填写 OPENAI_BASE_URL / OPENAI_API_KEY / JUDGE_* / RUNTIME_IMAGE_REPO
```

### 2. 使用示例题库启动
```bash
mkdir -p ./runtime/harbor_tasks ./runtime/runs ./runtime/eval-kb
docker compose up -d --build
# 打开 http://localhost:18099
```

### 3. 挂载私有 UI 或私有题库（防冲突核心用法）
在 `docker-compose.yml` 中取消对应挂载注释即可：
- **覆盖默认 UI**（保留内网自定义前端改版）：`- ./custom-ui:/app/web/static:ro`
- **热替换题库**（免重建镜像、免重启容器）：`- ./your-private-bank:/app/data/bank`

---

## 三、目录结构

```text
db-agent-harbor-eval/
├── engine/                     # 核心评测引擎（协同开发重点）
├── web/
│   ├── server.py               # REST API 层（变更需同步更新 API_CONTRACT.md）
│   └── static/index.html       # 默认基础版调试 UI
├── tools/
│   ├── inject_real_db_faults.py# PG/GaussDB 真库四重故障并发注入 + Ground Truth 采集工具
│   └── convert_to_harbor.py    # YAML 题库转 Harbor 标准目录脚本
├── examples/bank/              # 脱敏通用示例题库（锁阻塞、死锁、VACUUM 膨胀）
├── docs/
│   ├── ARCHITECTURE.md         # 底层原理与三层判卷机制详解
│   └── API_CONTRACT.md         # 前后端 REST API 契约
├── Dockerfile.harbor-runner
├── docker-compose.yml
├── requirements.txt
└── .env.example
```

---

## 四、协同开发规范
1. **严禁提交敏感信息**：禁止提交 `.env`、真实密钥、内网 IP/域名、私有规范原文、历史运行日志（`runs/`）及离线大包（`wheels/`、`*.zip`、`*.tar`）。
2. **保护 API 兼容**：修改 `web/server.py` 或 `engine/` 返回字段时，保持向后兼容并同步更新 `docs/API_CONTRACT.md`，避免破坏外部挂载的定制 UI。
