# 前后端 REST API 契约（保护定制 UI 兼容性）

> **重要约定**：私有/内网定制 UI 通过挂载 `/app/web/static:ro` 独立演进。协同修改 `web/server.py` 或 `engine/` 时，以下接口路径与核心响应字段必须保持**向后兼容**（允许新增字段，禁止无通知删除或重命名既有字段）。

| 方法 | 路径 | 用途 | 核心请求/响应字段 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/preflight` | 环境自检 | 返回 `ready`, `harbor_ok`, `docker_ok`, `available_tags`, `kb_available`, `model_key_ok`, `auth_mode`, `total_questions`, `missing` |
| `GET` | `/api/questions` | 获取全部考题与分类 | 返回 `{"questions": [...], "aspects": {...}}` |
| `POST` | `/api/questions` | 新增单道考题 | Body 含题干、分类、要点、快照与 `tag`，返回 `{"ok": true, "question": {...}}` |
| `PUT` | `/api/questions/{id}` | 修改指定考题 | 返回 `{"ok": true, "question": {...}}` |
| `DELETE` | `/api/questions/{id}` | 删除指定考题 | 返回 `{"ok": true, "deleted": "<id>"}` |
| `GET` | `/api/exams` | 历次评测记录列表 | 返回 `{"runs": [{"run_id", "label", "tag", "status", "avg_score", "pass_rate", "veto_count", "gate_passed", ...}]}` |
| `GET` | `/api/exams/{run_id}` | 单次评测完整成绩单 | 返回完整 `run` 对象，含 `results[]`（逐题 `score`, `veto_hit`, `passed`, `failed`, `answer`, `tools_used`, `duration_sec`） |
| `POST` | `/api/exams/start` | 启动新一轮隔离评测 | Body: `{"tag": "v1.5.0", "scope": "all\|smoke\|pair_snap\|single_h4\|static22\|kb3"}`，返回 `{"ok": true, "run": {...}}` |
