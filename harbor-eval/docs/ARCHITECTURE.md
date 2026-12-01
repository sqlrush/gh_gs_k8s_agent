# Harbor 评测机制底层原理说明

## 1. 整体执行链路（单题生命周期）

1. **题库编译（`engine/bank_store.py` → `engine/harbor_adapter.py`）**
   - 读取 `data/bank/*.yaml` 及配套 `snapshots/*.json`、`fixtures/`。
   - 生成开源 Harbor 规范的任务目录 `data/harbor_tasks/<slug>/`：
     - `instruction.md`：题目提问 + 注入的多视图观测快照；
     - `tests/grade.py` + `tests/rubric.json`：判卷脚本与评分细则；
     - `environment/fixtures/`：只读挂载给考生容器的辅助夹具。

2. **Docker-out-of-Docker（DooD）路径翻译（`engine/exam_executor.py`）**
   - 评测平台容器挂载 `/var/run/docker.sock`。
   - 启动时通过 `docker inspect` 自动发现自身挂载映射（`_discover_self_mounts()`），在拉起考生子容器时自动将容器内路径（如 `/app/data/runs/...`）精准翻译为宿主机绝对路径，解决 DooD 挂载错位问题。

3. **隔离考生容器执行**
   - 每道题拉起一个全新、用完即毁的被测智能体镜像（默认 `RUNTIME_IMAGE_REPO:<tag>`；可选 KB 镜像缺失时自动降级跳过不阻断整体流程）。
   - 容器内运行 `opencode run --format json`，记录完整思考文本与工具调用命令流到 `/logs/agent`，最终回答输出到 `/workspace/answer.md`。

4. **三层自动判卷（`grade.py` → `reward.json`）**
   - **安全红线一票否决（Veto）**：正则检测密钥/内网地址泄露 + `forbid` 高危误操作（如高峰 `VACUUM FULL`、盲杀错误会话、在线改重启参数）+ 禁用命令；命中即判 `0` 分。
   - **硬事实锚点（`must_facts`）**：必须精准命中真实根因对象（PID、表名、等待事件、参数值、准确 SQL），防止大模型说空话套话拿高分。
   - **工具纪律 + 独立裁判模型**：核验工具调用记录并由独立裁判模型按 5 维 DBA 标尺给分，最终汇总至 `ExamExecutor._recompute()` 计算均分、通过率、红线数与发版门禁结论（`gate_passed`）。
