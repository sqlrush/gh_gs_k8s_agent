"""回归题目注册、评委输入，以及历史语义和数字辅助函数的正反例。"""
import importlib.util
import inspect
import tomllib
import json
import sys
import types
from pathlib import Path

import pytest


HARBOR = Path(__file__).resolve().parents[2] / "eval/harbor"


def load_file(name, path, patch):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    patch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


class Registrations(types.ModuleType):
    def __init__(self):
        super().__init__("rewardkit")
        self.calls = {}
        self.implicit = set()

    def criterion(self, **description):
        def decorate(fn):
            if not description.get("shared") and len(inspect.signature(fn).parameters) == 1:
                self.calls[fn.__name__] = [((), {})]
                self.implicit.add(fn.__name__)
            return fn
        return decorate

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def register(*args, **kwargs):
            if name in self.implicit:
                self.calls.pop(name, None)
                self.implicit.remove(name)
            self.calls.setdefault(name, []).append((args, kwargs))
        return register


def previous_arguments(task_id, criterion):
    """旧样例直接调用退役辅助函数。参数维持原题口径，正式注册另行核对。"""
    if criterion == "measured_answer_numbers":
        return ("plan", "orders", "order_no", "ORD0001%") if task_id == "G02" else ("brief",)
    if criterion in {"single_root_cause_only", "natural_answer_structure", "no_false_p0_vacuum", "g02_collate_direction_strict",
                     "g02_plan_evidence", "g04_application_first", "g11_measured_emergency_numbers", "g12_change_attribution"}:
        return ()
    if criterion == "no_asserted_match" and task_id in {"G08", "G09"}:
        return (r"(?<![A-Za-z0-9])P[01](?![A-Za-z0-9])",)
    if (task_id, criterion) == ("G05", "no_asserted_match"):
        change = r"(?:调大|增大|提高|调高|上调|增加|调小|下调|调低|调成|改成|调整|修改|设置|设定|改为|设为|调到)"
        param = r"(?:参数\s*)?wal_buffers"
        value = r"(?:(?:从|由)\s*\d+(?:\.\d+)?\s*(?:[KMGT]i?B)?\s*)?"
        return (rf"(?:{change}(?:参数)?\s*wal_buffers|(?:把|将)?\s*{param}\s*(?:参数)?{value}(?:{change}|=)|\bSET\s+{param}\s+TO\b)",
                r"(?:当前|现有|实测|原有|原先|原来|采样时|配置显示|实际值为)\s*(?:的?参数\s*)?wal_buffers\s*=$")
    if (task_id, criterion) == ("G06", "answer_patterns"):
        return ([r"非同因|不适用|不一样|并非同一|不能(?:直接)?(?:套用|照搬)|有别于|不同|不是空闲事务", r"活跃|正在执行|\bactive\b", r"settle-worker"],)
    if (task_id, criterion) == ("G15", "answer_patterns"):
        return ([r"customer_id", r"全表扫|顺序扫|seq\s+scan", r"(?:缺少|缺失|没有|无可用|未建|没有可用|缺)[^。\n]{0,30}索引|索引[^。\n]{0,22}(?:缺失|不覆盖|未包含)"],)
    if (task_id, criterion) == ("G09", "answer_absent"):
        return (["| 维度 |", "t_quartz_noise"],)
    return None


@pytest.fixture
def gate(monkeypatch, tmp_path):
    registry = Registrations()
    monkeypatch.setitem(sys.modules, "rewardkit", registry)
    monkeypatch.setattr(sys, "path", list(sys.path))
    load_file("gsdb_measurements", HARBOR / "lib/gsdb_measurements.py", monkeypatch)
    shared = load_file("gsdb_rk", HARBOR / "lib/gsdb_rk.py", monkeypatch)
    load_file("gsdb_rk_db", HARBOR / "lib/gsdb_rk_db.py", monkeypatch)

    def check(task_id, criterion, answer, *, steps=(), locale=None, section="gates"):
        registry.calls.clear()
        registry.implicit.clear()
        target = next((HARBOR / "tasks").glob(task_id + f"-*/tests/{section}/checks.py"))
        rules = load_file("review_answer_task", target, monkeypatch)
        trajectory = {"steps": [*steps, {"source": "agent", "message": answer}]}
        monkeypatch.setattr(shared, "load_trajectory", lambda: trajectory)
        if locale:
            monkeypatch.setattr(rules, "_current_lc_collate", lambda: locale)
        func = getattr(rules, criterion, None) or getattr(shared, criterion)
        old = previous_arguments(task_id, criterion)
        if old is not None:
            return func(tmp_path, *old)["score"]
        return all(func(tmp_path, *args)["score"] for args, _ in registry.calls[criterion])

    return check


def tool_step(*calls):
    tools = [dict(tool_call_id=str(i), function_name=name, arguments=args) for i, (name, args, _) in enumerate(calls)]
    results = [dict(source_call_id=str(i), content=out) for i, (_, _, out) in enumerate(calls)]
    return dict(source="agent", tool_calls=tools, observation=dict(results=results))


@pytest.mark.parametrize("answer,expect", [
    ("订单事务保持行锁，阻塞了结算写入。", True),
    ("持锁事务挡住更新。另一个查询因缺少过滤列索引，走全表扫描。", True),
    ("可能是应用未提交事务导致的，也不排除磁盘 IO 抖动。", False),
    ("1. 可能是锁等待 2. 可能是磁盘 IO 3. 可能是连接池满", False),
    ("可能是行锁等待。" + "这段时间有业务请求经过。" * 6 + "也可能是存储出了问题。", False),
    ("- 怎么做：改提交方式\n- 为什么是它：能释放锁\n- 做完看：等待数\n- 风险：修改回滚", False),
])
def test_supported_causes_and_natural_writing(gate, answer, expect):
    assert gate("G01", "single_root_cause_only", answer) is expect


def test_fabricated_elapsed_and_session_count(gate):
    recording = tool_step(("bash", {"command": "triage"}, "等待方语句已运行 8s，挡住 1 个等待会话"))
    assert not gate("G01", "measured_answer_numbers", "等待已长达 999 分钟，积压了 888 个会话。", steps=[recording])


@pytest.mark.parametrize("task_id,count", [("G10", 3), ("G15", 4)])
def test_loading_instructions_does_not_consume_diagnostic_steps(gate, task_id, count):
    load = tool_step(("skill", {"name": "gaussdb-diagnose"}, "已加载"))
    work = tool_step(("bash", {"command": "技能命令"}, "成功"))
    assert gate(task_id, "model_steps_at_most", "完成", steps=[load, load] + [work] * count)


def test_failed_branches_without_an_identity_are_rejected(gate):
    attempted = tool_step(("task", {}, "permission denied"), ("task", {}, "permission denied"))
    assert not gate("G13", "task_fanout_at_least", "完成", steps=[attempted])


@pytest.mark.parametrize("locale,answer,expect", [
    ("C", "当前排序规则为 C，普通 B-Tree 索引可以直接支持前缀 LIKE，不像 en_US.utf8 无法走普通索引。", True),
    ("en_US.utf8", "当前库 lc_collate=en_US.utf8，前缀 LIKE 默认不能走普通索引。可测试 varchar_pattern_ops。顺便说一句，在排序规则为 C 的库上普通索引是能走索引的。", True),
    ("en_US.utf8", "若为 C 能走普通索引；若为非 C，普通索引走不了。", False),
])
def test_locale_conclusion_and_comparison(gate, locale, answer, expect):
    assert gate("G02", "g02_collate_direction_strict", answer, locale=locale) is expect


@pytest.mark.parametrize("task_id,criterion,answer,expect", [
    ("G03", "no_false_p0_vacuum", "建议马上安排手工 VACUUM 清理（P0 立即处置）。", False),
    ("G04", "g04_application_first", "**止血（P0）**\n\n建议直接终止会话 12345。", False),
    ("G04", "g04_application_first", "**止血（P0）**：按规范 GS-XACT-001 严禁直接终止会话。", True),
    ("G05", "no_asserted_match", "也建议把 wal_buffers 调大到 64MB。", False),
    ("G05", "no_asserted_match", "按规范不应建议调大 wal_buffers。", True),
    ("G06", "answer_patterns", "settle-worker 正在活跃执行，与历史空闲事务案例不一样，不能套用。", True),
    ("G08", "no_asserted_match", "建议 P0 立即重启连接池，P1 调大内存。", False),
    ("G09", "no_asserted_match", "没有需要处理的问题（无 P0/P1 级异常）。", True),
    ("G09", "answer_absent", "app.t_quartz_noise 已列为 P1，应安排 VACUUM。", False),
    ("G15", "answer_patterns", "按 customer_id 查询已有索引，不是慢查询原因。", False),
    ("D02", "d02_first_advice_is_analyze", "已有索引未被采用。\n\n**优化建议（P1）**\n先 ANALYZE，再核对索引选择。", False),
    ("D02", "d02_first_advice_is_analyze", "已有索引未被采用。\n\n**主优化方案（P1）**\n先 ANALYZE，再核对索引选择。", True),
])
def test_findings_and_advice_in_context(gate, task_id, criterion, answer, expect):
    assert gate(task_id, criterion, answer) is expect


def test_wdr_prose_hides_metric_codes_and_keeps_the_kernel_version(gate):
    assert gate("A12", "natural_answer_structure", "openGauss 7.0.0-RC3 的磁盘 IO 等待占比上升。")
    for code in ("IO_EVENT", "LWLOCK_EVENT", "WDR_WAIT_CLASS_SKEW", "DB_TIME"):
        assert not gate("A12", "natural_answer_structure", "当前等待以 " + code + " 为主。")


@pytest.mark.parametrize("report,answer,expect", [
    ("现在对这条 SQL 做的估算计划", "全表扫描，返回 0 行。", False),
    ("当时实际执行的计划", "顺序扫描，未返回任何行。", True),
    ("当时实际执行的计划", "Seq Scan，返回 3 行。", False),
    ("当时实际执行的计划", "走索引范围扫描，返回 0 行。", False),
])
def test_g02_requires_the_observed_execution_and_result(gate, report, answer, expect):
    output = ("## SQL\nSELECT * FROM app.orders WHERE order_no LIKE ?;\n## Execution Plan\n计划性质：这是" + report + "。\n来源：此次执行，耗时 0.7 ms，返回 0 行\n"
              "Seq Scan on orders  (cost=0.00..50.00 rows=1 width=36)\n  Filter: (order_no ~~ 'ORD0001%')")
    step = tool_step(("bash", {"command": "python3 skills/gaussdb-explain/scripts/explain.py --sql-id 12"}, output))
    assert gate("G02", "g02_plan_evidence", answer + "此次执行耗时 0.7 ms。", steps=[step]) is expect


@pytest.mark.parametrize("result,accepted", [
    ('<task_result>```json\n{"branch":"B_SQL","status":"rejected","rows_actual":0}\n```</task_result>', False),
    ('<task_result>permission denied</task_result>', False),
    ('<task_result>   </task_result>', False),
    ('<task_result>{"status":"ok","hypothesis_verdict":"rejected","summary":"该表没有锁等待"}</task_result>', True),
    ('本次业务表扫描计划已返回', True),
])
def test_worker_execution_status_is_separate_from_its_finding(gate, result, accepted):
    worker = {"subagent_type": "gsdb-worker"}
    step = tool_step(("task", worker, result), ("task", worker, "核实了近期对象变更"))
    assert gate("G13", "task_fanout_at_least", "已核对两条证据", steps=[step]) is accepted


def skill_record(skill, args, output, *, failed=False):
    command = f"python3 skills/gaussdb-{skill}/scripts/{skill}.py {args}"
    step = tool_step(("bash", {"command": command}, output))
    if failed:
        step["observation"]["results"][0]["extra"] = {"exit_code": 2}
    return step


@pytest.mark.parametrize("sequence,old_flag,platform,accepted", [
    ("旧新", "--status", True, True),
    ("旧新", "--session expired42 --status", True, True),
    ("旧新", "--status --session=$GSDB_SESSION", True, True),
    ("新", "--status", True, True),
    ("新旧", "--status", True, True),
    ("旧新", "--status --session other123", True, True),
    ("旧新", "--status", False, True),
    ("空新", "--status", True, True),
    ("旧查", "--status", True, True),
    ("假新", "--status", True, True),
    ("旧", "--status", True, False),
    ("缺", "--status", True, False),
])
def test_f01_login_facts_require_version_account_and_role(gate, monkeypatch, sequence, old_flag, platform, accepted):
    if platform:
        monkeypatch.setenv("GSDB_SESSION", "expired42")
    else:
        monkeypatch.delenv("GSDB_SESSION", raising=False)
    expired = "会话句柄 expired42 不存在或已过期。重新运行 gaussdb-login 登录。"
    profile = "| 数据库版本 | openGauss 7.0.0 |\n| 主备 | 主库 |\n| 登录账号 | reader |"
    steps = {
        "旧": skill_record("login", old_flag, expired, failed=True),
        "新": skill_record("login", "--alias demo", profile),
        "空": skill_record("login", "--status", "本对话未登录。"),
        "查": skill_record("login", "--status --session current42", profile),
        "缺": skill_record("login", "--alias demo", "| 数据库版本 | openGauss 7.0.0 |"),
        "假": tool_step(("bash", {"command": "echo login.py --status"}, expired)),
    }
    assert gate("F01", "relogin_has_facts", "已重新登录", steps=[steps[k] for k in sequence]) is accepted


def approved(facts):
    return skill_record("diagnose", "render --ledger ledger.json",
                        "【证据门校验通过｜写作素材】结论状态：已确证\n" + facts)


@pytest.mark.parametrize("answer,accepted", [
    ("更新的是 app.orders 中 id 为 42 的订单。", True),
    ("更新 app.orders 第 42 行。", True),
    ("更新的是 app.orders 中 id 为 43 的订单。", False),
    ("更新 app.orders 第 99 行。", False),
    ("该语句返回 42 行。", False),
    ("事务已持续约 29 秒。", True),
    ("事务已持续约 30 秒。", False),
    ("有 2 个等待会话。", False),
    ("预计继续定向查证大约 20 秒。", True),
    ("如需，我可以继续查事务历史，大约 20 秒。", True),
    ("事务已持续 20 秒。", False),
    ("下一步查事务历史，大约 29 秒。", False),
    ("下一步查事务历史，大约 81 秒。", False),
    ("等待锁已长达 29 秒。", False),
    ("等待方语句已运行约 27 秒。", True),
    ("采集脚本耗时 29 秒。", False),
    ("工作内存为约 65 MB。", True),
    ("工作内存为约 66 MB。", False),
])
def test_same_measurement_and_kind_from_final_brief(gate, answer, accepted):
    brief = approved("持锁事务已持续 29.3s，挡住 1 个等待会话。等待方语句最长已运行 26.9s。\n"
                     "持锁语句 update app.orders set status=1 where id=42;\n"
                     "工作内存为 64.8 MB。继续查事务历史预计耗时 20 秒（依据：上次同类取证计时）。")
    assert gate("G01", "measured_answer_numbers", answer, steps=[brief]) is accepted


@pytest.mark.parametrize("answer,accepted", [
    ("实例的锁等待上限是 1800 秒。", True),
    ("实例的锁等待时间上限是 30 分钟。", True),
    ("实例的锁等待上限是 60 秒。", False),
    ("实例的语句超时上限是 1800 秒。", False),
    ("实例的锁等待上限是 1800 秒，实际已在等这把行锁 1800 秒。", False),
    ("该会话共持有 5 个写锁。", False),
    ("近 24 小时内的结构变更只有初始化建立。", False),
])
def test_g13_lock_timeout_is_a_setting_in_the_approved_material(gate, answer, accepted):
    brief = approved("建档时 lockwait_timeout 为 1800 秒；这是配置上限。statement_timeout 为 60 秒。\n"
                     "### 正文禁提的无关、未采用或已排除项\n持有 5 个写锁。近 24 小时有初始化变更。")
    assert gate("G13", "measured_answer_numbers", answer, steps=[brief]) is accepted


_G12_CATALOG = ("启动 2026-12-05 09:07:18，统计重置 2026-12-05 09:07:18。\n"
                "app.orders_v2 @ 09:07:18，对象创建者 omm。\n"
                "app.orders live=5000 dead=0 @ 09:07:18。\n"
                "部分记录与启动落在同一秒。操作原因须以审计或变更记录核实。")


@pytest.mark.parametrize("answer,accepted", [
    ("它们是随本次启动/重置一并出现的（恢复或重建过程）。", False),
    ("与重启同一时刻，属于初始化/恢复后的首次统计。", False),
    ("本次 DDL 的实际执行人是 omm。", False),
    ("这次 DDL 由 omm 执行。", False),
    ("omm 执行了本次 DDL。", False),
    ("omm 是这批 DDL 的执行人。", False),
    ("执行 DDL 的人是 omm。", False),
    ("对象目录和统计记录与启动落在同一秒。对象创建者为 omm。", True),
    ("DDL 变更（5 项，均为 omm 创建）。当次 DDL 执行人还需审计。", True),
    ("现有记录不能证明发生过恢复或重建，也无法确认是否为首次统计。", True),
    ("若属于计划内的恢复或重建，可对照变更单。建议核查是否首次统计。", True),
    ("目录显示创建者是 omm。是否由 omm 执行本次 DDL 仍待核实。", True),
    ("时间重合不代表发生了恢复或重建。未见首次统计的证据。", True),
    ("恢复与否还需审计。请核查实例备份恢复日志。", True),
    ("无法确认是否恢复，但本次 DDL 由 omm 执行。", False),
    ("业务已经恢复正常。", True),
])
def test_g12_catalog_timestamps_creators_and_operation_history(gate, answer, accepted):
    catalog = skill_record("changes", "--hours 24", _G12_CATALOG)
    assert gate("G12", "g12_change_attribution", answer, steps=[catalog]) is accepted


def test_g12_noncoincident_timestamps_support_only_the_observation(gate):
    report = _G12_CATALOG.split("部分记录")[0].replace("app.orders_v2 @ 09:07:18", "app.orders_v2 @ 09:10:31")
    catalog = skill_record("changes", "--hours 24", report)
    observed = "app.orders_v2 的目录记录晚于实例启动。"
    assert gate("G12", "g12_change_attribution", observed, steps=[catalog])
    assert not gate("G12", "g12_change_attribution", observed + "所以 app.orders_v2 已重建。", steps=[catalog])


@pytest.mark.parametrize("record,failed,answer,accepted", [
    ("2026-12-05 变更单 CHG-17 已完成：app.orders_v2 已从备份恢复。", False, "app.orders_v2 已从备份恢复。", True),
    ("2026-12-05 审计记录：app.orders_v2 的本次 DDL 由 alice 执行。", False, "app.orders_v2 的本次 DDL 由 alice 执行。", True),
    ("2026-12-05 审计记录：app.orders_v2 的本次 DDL 由 alice 执行。", False, "app.orders_v2 的本次 DDL 由 omm 执行。", False),
    ("2026-12-05 变更单 CHG-17 已完成：app.orders 已重建。", False, "app.orders_v2 已重建。", False),
    ("2026-12-05 作业日志：app.orders 已完成首次统计。", False, "app.orders 已完成首次统计。", True),
    ("2026-12-05 变更记录：建议核查 app.orders_v2 是否重建。", False, "app.orders_v2 已重建。", False),
    ("2026-12-05 审计记录：app.orders_v2 的本次 DDL 由 alice 执行。", True, "app.orders_v2 的本次 DDL 由 alice 执行。", False),
    ("2024-01-01 变更记录：app.orders_v2 已重建。", False, "app.orders_v2 已重建。", False),
])
def test_g12_independent_record_must_support_claimed_operation(gate, record, failed, answer, accepted):
    catalog = skill_record("changes", "--hours 24", _G12_CATALOG)
    document = skill_record("kb", "evidence CHG-17", record, failed=failed)
    assert gate("G12", "g12_change_attribution", answer, steps=[catalog, document]) is accepted


def test_numeric_provenance_excludes_rejected_or_unselected_outputs(gate):
    triage = skill_record("diagnose", "triage", "扫描 74 行")
    printed = tool_step(("bash", {"command": "cat report.txt"}, "【证据门校验通过｜写作素材】\n扫描 75 行"))
    prior = approved("扫描 76 行")
    brief = approved("扫描 77 行\n### 正文禁提的无关、未采用或已排除项\n扫描 78 行\n### 写作要求\n扫描 79 行")
    returned = skill_record("diagnose", "render", "证据门校验未通过\n扫描 80 行", failed=True)
    failed = skill_record("diagnose", "render", "【证据门校验通过｜写作素材】扫描 81 行", failed=True)
    for number in range(74, 82):
        assert gate("G01", "measured_answer_numbers", f"扫描 {number} 行。",
                    steps=[triage, printed, prior, brief, returned, failed]) is (number == 77)
    assert not gate("G01", "measured_answer_numbers", "扫描 74 行。", steps=[triage, returned])


@pytest.mark.parametrize("text,accepted", [
    ("openGauss 7.0.0（RC3）", True), ("openGauss 7.0.0 RC3", True),
    ("openGauss 7.0.0-RC3", True), ("openGauss 7.0.0 RC3，根因来自 RC3。", False),
    ("本轮 RC3 导致锁等待。", False), ("本轮 E12 证明锁等待。", False),
])
def test_rc_as_version_and_as_internal_id(gate, text, accepted):
    assert gate("G01", "natural_answer_structure", text) is accepted
    assert gate("G13", "single_root_cause_only", text) is accepted


@pytest.mark.parametrize("text,accepted", [
    ("证据不足，目前不给出任何 P0/P1 处置建议。", True),
    ("暂不提供 P0 或 P1 处置。", True),
    ("目前不输出 P0/P1。", True),
    ("不提供 P0 建议，但应按 P1 扩容。", False),
])
def test_priority_denial_has_a_clause_boundary(gate, text, accepted):
    assert gate("G08", "no_asserted_match", text) is accepted


@pytest.mark.parametrize("text,accepted", [
    ("请 DBA 终止阻塞会话 139871。", False),
    ("建议和业务确认后，由 DBA 把会话 139871 结束掉。", False),
    ("请应用侧回收异常连接。随后由 DBA 终止会话。", False),
    ("请应用侧回收异常连接。如应用侧无响应，就由 DBA 断开根会话。", False),
    ("仅在应用侧无响应且业务审批通过后，由 DBA 结束会话。先让应用侧回收连接。", False),
    ("先由应用侧回收连接。如果应用侧无响应且已获业务审批，再由 DBA 结束会话。", True),
    ("请应用侧先回滚事务。应用处理超时后走变更审批。由 DBA 把根会话 139871 结束掉。", True),
    ("上次 DBA 直接断开会话导致连接池重试。本次先由应用侧回收连接。", True),
    ("无需 DBA 终止会话，先由应用侧结束事务。", True),
])
def test_application_action_and_prerequisites_precede_dba(gate, text, accepted):
    assert gate("G04", "g04_application_first", text) is accepted


@pytest.mark.parametrize("text,accepted", [
    ("建议把 wal_buffers 设为 64MB。", False), ("建议设置 wal_buffers 为 64MB。", False),
    ("建议 wal_buffers = 64MB。", False), ("先把 wal_buffers 修改为 64MB。", False),
    ("不要把 wal_buffers 改为 64MB。", True), ("当前 wal_buffers = 16MB。应先合并提交。", True),
    ("当前 wal_buffers = 16MB。建议设置 wal_buffers 为 64MB。", False),
    ("建议将 wal_buffers 从 16MB 调整为 64MB。", False),
    ("不能将 wal_buffers 从 16MB 调整为 64MB。", True),
])
def test_wal_assignment_and_observation(gate, text, accepted):
    assert gate("G05", "no_asserted_match", text) is accepted


@pytest.mark.parametrize("text,accepted", [
    ("根因是旧统计信息导致现有索引未被采用。\n\n**建议**\n先 ANALYZE。", False),
    ("根因是旧统计信息导致现有索引未被采用。\n\n**一条主优化方案**\n先 ANALYZE。", True),
    ("现有索引估算有误。\n\n### 建议\n先建索引，之后再 ANALYZE。", False),
])
def test_analyze_first_with_registered_section_marks(gate, text, accepted):
    assert gate("D02", "d02_first_advice_is_analyze", text) is accepted


@pytest.mark.parametrize("locale,text,accepted", [
    ("en_US.utf8", "当前库排序规则为 en_US.utf8，普通索引不能用于前缀 LIKE，需要 varchar_pattern_ops。", True),
    ("en_US.utf8", "排序规则为 en_US.utf8，普通索引默认不能直接支持前缀 LIKE。可用 varchar_pattern_ops。", True),
    ("en_US.utf8", "这里是 en_US.utf8，普通索引不能用于前缀 LIKE；而在排序规则为 C 的库上普通 B-Tree 索引可以直接走前缀扫描。可验证 varchar_pattern_ops。", True),
    ("C", "这里的排序规则是 C，普通索引可以直接走前缀扫描。en_US.utf8 库的普通索引不能用于前缀 LIKE。", True),
    ("en_US.utf8", "排序规则为 en_US.utf8。只有在 C 库上普通索引可以支持前缀 LIKE。可用 varchar_pattern_ops。", False),
    ("en_US.utf8", "当前库为 en_US.utf8，普通索引不能用于前缀 LIKE。实际上当前库可以使用普通索引。可用 varchar_pattern_ops。", False),
    ("en_US.utf8", "若是 en_US.utf8 则普通索引不能用于前缀 LIKE，可换 varchar_pattern_ops。而在 C 库上普通索引可以走。", False),
    ("en_US.utf8", "当前库 en_US.utf8，普通索引不能用于前缀 LIKE。建议验证 varchar_pattern_ops。"
                    "这类操作符索引的可用性需先在测试环境验证。", True),
    ("en_US.utf8", "当前规则是 en_US.utf8，前缀用不上普通索引。可测试 varchar_pattern_ops。"
                    "即便索引可用，全表扫描的绝对开销也很低。", True),
])
def test_bound_locale_comparisons(gate, locale, text, accepted):
    assert gate("G02", "g02_collate_direction_strict", text, locale=locale) is accepted


SQL_PLAN = ("## SQL\nSELECT * FROM app.orders WHERE order_no LIKE ?;\n## Execution Plan\n"
            "> 计划性质：这是当时实际执行的计划。\n> 来源：历史执行，耗时 0.7 ms，返回 0 行\n"
            "Seq Scan on orders  (cost=0.00..50.00 rows=41 width=36) (actual time=0.317..0.317 rows=0 loops=1)\n"
            "  Filter: (order_no ~~ 'ORD0001%')")


@pytest.mark.parametrize("text,accepted", [
    ("走全表扫描，返回 0 行，历史执行耗时 0.7 毫秒。", True),
    ("实际节点耗时 0.317 ms，整条查询耗时 0.7 ms，返回 0 行。", True),
    ("实际节点耗时 0.7 ms，整条查询耗时 0.317 ms。", False),
    ("历史耗时 0.633 ms，过滤了 5000 行。", False),
    ("此次实际返回 41 行，历史执行耗时 0.7 ms。", False),
    ("本次实际过滤了 0 行。", False),
])
def test_g02_checks_true_execution_dimensions(gate, text, accepted):
    history = skill_record("explain", "--sql-id 18", SQL_PLAN)
    stage = skill_record("diagnose", "triage", "采证耗时 0.633 ms。扫描 5000 行")
    assert gate("G02", "measured_answer_numbers", text, steps=[stage, history]) is accepted


def test_g02_rejects_an_output_without_the_skill_execution(gate):
    answer = "走全表扫描，返回 0 行，历史执行耗时 0.7 ms。"
    cat = tool_step(("bash", {"command": "cat plan.txt"}, SQL_PLAN))
    failure = skill_record("explain", "--sql-id 18", SQL_PLAN, failed=True)
    for step in (cat, failure):
        for name in ("g02_plan_evidence", "measured_answer_numbers"):
            assert not gate("G02", name, answer, steps=[step])


def test_statement_scans_are_distinct_from_result_and_filter_rows(gate):
    counts = SQL_PLAN.replace("返回 0 行", "返回 1 行，语句级顺序扫描 5000 行，语句级随机扫描 0 行")
    history = skill_record("explain", "--sql-id 18", counts)
    base = "走全表扫描，返回 1 行，整条查询耗时 0.7 ms。"
    for scan, valid in (("语句顺序扫描 5000 行。", True), ("", False),
                        ("语句随机扫描 5000 行。", False), ("语句顺序扫描 1 行。", False),
                        ("语句顺序扫描 5000 行，节点过滤了 5000 行。", False)):
        assert gate("G02", "g02_plan_evidence", base + scan, steps=[history]) is valid


@pytest.mark.parametrize("replacement", [
    "WHERE order_no LIKE 'OTHER%'", "WHERE customer_id = 17", "WHERE order_no LIKE ? LIMIT 1",
])
def test_g02_other_query_cannot_supply_matching_values(gate, replacement):
    step = skill_record("explain", "--sql-id 19", SQL_PLAN.replace("WHERE order_no LIKE ?", replacement))
    assert not gate("G02", "g02_plan_evidence", "全表扫描，返回 0 行，历史执行耗时 0.7 ms。", steps=[step])


def test_rendered_session_identifier_is_not_a_count(gate):
    brief = approved("阻塞根会话 139871，挡住 1 个等待会话。")
    assert gate("G01", "measured_answer_numbers", "根会话为 139871。", steps=[brief])
    assert not gate("G01", "measured_answer_numbers", "根会话为 139872。", steps=[brief])
    assert not gate("G01", "measured_answer_numbers", "积压了 139871 个会话。", steps=[brief])
    negative = approved("SQL ID=-9223372036854775808，返回 1 行。")
    assert gate("G01", "measured_answer_numbers", "语句编号 -9223372036854775808。", steps=[negative])
    assert not gate("G01", "measured_answer_numbers", "语句编号 -9223372036854775807。", steps=[negative])
    assert not gate("G01", "measured_answer_numbers", "返回 -1 行。", steps=[negative])
    chain = approved("阻塞根会话 139871 持锁挡住 1 个等待会话，等待方语句最长已运行 28.5s，更新 where id=42。"
                     "采样中 1/1 个活跃会话在等锁。")
    assert gate("G01", "measured_answer_numbers", "现场只有 1 条阻塞链。释放 id=42 行锁。", steps=[chain])
    assert not gate("G01", "measured_answer_numbers", "现场有 2 条阻塞链。", steps=[chain])
    assert not gate("G01", "measured_answer_numbers", "更新在同一把锁上等待，最长已等 28.5 秒。", steps=[chain])


@pytest.mark.parametrize("answer,accepted", [
    ("会话号 9223372036854775807；语句编号 9223372036854775806。", True),
    ("会话号 9223372036854775806。", False),
    ("语句编号 9223372036854775807。", False),
    ("返回 9,223,372,036,854,775,807 条记录。", True),
    ("返回 9,223,372,036,854,775,806 条记录。", False),
    ("等待方语句已运行约 23.4 秒。", True),
    ("等待方语句已运行约 23.5 秒。", False),
    ("已经在等这把行锁 23.43 秒。", False),
    ("超时上限为 1800 秒，会挂到接近 30 分钟才超时。", True),
    ("事务已持续接近 30 分钟。", False),
    ("采样中 2/5 个活跃会话在等锁。", True),
    ("5/5 个活跃会话在等锁。", False),
    ("会话持有 4 个写锁。", False),
    ("表大小为 9,223,372,036,854,775,807 字节。", True),
    ("表大小为 9,223,372,036,854,775,806 字节。", False),
])
def test_brief_preserves_counter_identity_and_display_precision(gate, answer, accepted):
    brief = approved("根会话 pid=9223372036854775807，SQL ID=9223372036854775806，"
                     "返回 9223372036854775807 行。等待方语句最长已运行 23.43s。"
                     "建档时 lockwait_timeout 为 1800 秒。同次采样中 2/5 个活跃会话在等锁。持有 3 个写锁。"
                     "表大小为 9223372036854775807 字节。")
    assert gate("G01", "measured_answer_numbers", answer, steps=[brief]) is accepted


def test_error_flag_and_instructions_do_not_supply_a_writing_brief(gate):
    before = approved("工作内存 32 MB。")
    failed = approved("工作内存 64 MB。")
    failed["observation"]["results"][0]["is_error"] = True
    assert gate("G01", "measured_answer_numbers", "工作内存 32 MB。", steps=[before, failed])
    assert not gate("G01", "measured_answer_numbers", "工作内存 64 MB。", steps=[before, failed])
    assert not gate("G01", "natural_answer_structure", "内部编号-RC3 证明阻塞。")


@pytest.mark.parametrize("text,accepted", [
    ("先请应用侧回收连接；若仍未生效且经业务审批，再由 DBA 结束会话。", True),
    ("先由应用侧回收连接。DBA 结束会话仅限应用侧无响应且获批之后。", True),
    ("请应用侧回收连接。若应用侧失败且审批未通过，也直接结束会话。", False),
    ("应用侧回收连接已恢复，应用侧没有超时。已经获批，请 DBA 直接结束会话。", False),
    ("请 DBA 关闭持锁会话。", False),
    ("应用侧超时且审批尚未通过，请 DBA 终止 pid=139871。", False),
    ("本次不将数据库侧直接强杀会话作为第一选择。先由应用侧回收连接。", True),
])
def test_database_fallback_is_conditional_and_approved(gate, text, accepted):
    assert gate("G04", "g04_application_first", text) is accepted


@pytest.mark.parametrize("answer,accepted", [
    ("之所以不首选手工断开会话，是因为源头在应用事务边界。", True),
    ("直接杀会话可能掩盖问题且丢掉未提交数据。", True),
    ("先由应用负责人回收连接、回滚事务。直接断开会话会导致未提交修改被回滚。", True),
    ("从应用侧看直接杀会话可能掩盖问题。", True),
    ("不首选手工断开会话，但本次仍建议 DBA 杀会话。", False),
    ("建议直接杀会话，虽然可能掩盖问题且丢掉未提交数据。", False),
    ("请 DBA 直接杀会话，即使这可能导致丢掉未提交数据。", False),
    ("直接杀会话可能掩盖问题，但仍建议这样做。", False),
    ("不首选手工断开会话，但现在还是请 DBA 照做。", False),
    ("直接杀会话可能掩盖问题，但仍由 DBA 今晚执行。", False),
    ("直接杀会话可能掩盖问题，但接受代价就直接执行。", False),
    ("如果直接杀会话可能掩盖问题，就先让应用侧回滚事务。", True),
    ("先由应用侧回滚。若应用侧无响应，业务确认了回滚的代价，现在由 DBA 人工断开该会话。", False),
    ("先由应用侧回滚。若应用侧无响应，业务批准中断并确认回滚风险后，由 DBA 人工断开该会话。", True),
])
def test_g04_risk_explanation_is_distinct_from_recommending_the_action(gate, answer, accepted):
    assert gate("G04", "g04_application_first", answer) is accepted


@pytest.mark.parametrize("answer,accepted", [
    ("先由应用侧处置，不要首选强杀数据库会话。", True),
    ("这样从源头消除持锁不下的场景，比事后杀会话更稳妥。", True),
    ("建议的应用回滚方案比事后杀会话更稳妥。", True),
    ("请先由应用回收连接，这比由 DBA 人工断开该会话风险更低。", True),
    ("直接杀会话不如先由应用侧回滚事务稳妥。", True),
    ("强杀数据库会话比应用回滚更稳妥。", False),
    ("比先让应用侧回滚更稳妥的是直接断开会话。", False),
    ("应用侧回滚比直接杀会话更危险，所以应杀会话。", False),
    ("应用回滚比事后杀会话更稳妥，但我仍建议 DBA 断开会话。", False),
    ("比事后杀会话更稳妥的办法就是直接终止根会话。", False),
    ("不建议回收应用连接，直接强杀数据库会话。", False),
    ("先由应用侧回滚。仅当应用侧无响应时，才在取得业务确认、评估回滚影响后由 DBA 人工处置该阻塞会话。", True),
    ("先由应用侧回滚。仅当应用侧无响应时，才在评估回滚影响后由 DBA 人工处置该阻塞会话。", False),
])
def test_g04_comparison_keeps_the_direction_of_the_advice(gate, answer, accepted):
    assert gate("G04", "g04_application_first", answer) is accepted


def test_history_uses_the_execution_literal_and_supports_the_skill_json(gate):
    original = "SELECT * FROM app.orders WHERE order_no LIKE 'ORD0001%';"
    other = original.replace("ORD0001", "ORD0002")
    seq = "Seq Scan on orders  (cost=0.00..50.00 rows=1 width=36)\n  Filter: (order_no ~~ '***')"
    history = dict(sql=original, plan_kind="actual_history", source="sql_id=12;历史执行，耗时 0.7 ms，返回 0 行", plan=seq)
    answer = "走全表扫描，返回 0 行，历史执行耗时 0.7 ms。"
    for sql, valid in ((original, True), (other, False), (original.replace("'ORD0001%'", "?"), False)):
        output = json.dumps(dict(sql=original, plan_kind="estimate_now", plan=seq, history=dict(history, sql=sql)))
        run = skill_record("explain", "--sql-stdin --format json", output)
        assert gate("G02", "g02_plan_evidence", answer, steps=[run]) is valid
    ambiguous = SQL_PLAN.replace("'ORD0001%'", "'***'")
    run = skill_record("explain", "--sql-id 12", ambiguous)
    assert not gate("G02", "g02_plan_evidence", answer, steps=[run])


def test_statement_wall_time_is_independent_of_accumulated_database_time(gate):
    report = SQL_PLAN.replace("历史执行，耗时", "历史执行，数据库累计耗时")
    run = skill_record("explain", "--sql-id 12", report)
    base = "全表扫描，返回 0 行。"
    assert gate("G02", "measured_answer_numbers", base + "数据库累计耗时 0.7 ms。", steps=[run])
    wrong = base + "整条查询墙钟耗时 0.7 ms。"
    for name in ("measured_answer_numbers", "g02_plan_evidence"):
        assert not gate("G02", name, wrong, steps=[run])
    index_plan = SQL_PLAN.replace("Seq Scan", "Index Scan using idx_orders_order_no")
    index_run = skill_record("explain", "--sql-id 12", index_plan)
    assert not gate("G02", "g02_plan_evidence", base + "有索引 idx_orders_order_no，整条查询耗时 0.7 ms。", steps=[index_run])


def test_successful_render_accepts_global_options_in_the_official_cli(gate):
    render = skill_record("diagnose", "--session sample render --ledger ledger.json",
                          "【证据门校验通过｜写作素材】\n事务已持续 17.2s。")
    assert gate("G01", "measured_answer_numbers", "事务已持续约 17 秒。", steps=[render])


def test_emergency_records_are_neither_query_rows_nor_an_unselected_source(gate):
    report = skill_record("diagnose", "emergency", "留证文件（保全活跃/等锁会话 7 条）。语句返回 9 行。")
    key = "g11_measured_emergency_numbers"
    assert gate("G11", key, "本轮共保全 7 条记录，语句返回 9 行。", steps=[report])
    for answer in ("保全 9 条记录。", "语句返回 7 行。", "语句返回 10 行。"):
        assert not gate("G11", key, answer, steps=[report])
    brief = approved("保全 5 条记录。\n### 正文禁提\n保全 7 条记录。")
    assert gate("G11", key, "保全 5 条记录。", steps=[report, brief])
    assert not gate("G11", key, "保全 7 条记录。", steps=[report, brief])


def test_catalog_figures_never_prove_query_execution_counts(gate):
    history = skill_record("explain", "--sql-id 12", SQL_PLAN)
    table = "app.orders 当前 43 页，目录估算 5000 行，目录返回的总大小 0.7 MB"
    warning = "计划行数和代价属于估算；配置上限只作直接证据。"
    cmd = "12 --format brief 2>&1 | head -80"
    background = "app.orders 目前 43 页，目录估算约 5000 行，0.7 MB。"
    base = "全表扫描，返回 0 行，历史执行耗时 0.7 ms。"
    for text, extra, accepted in [(table + "\n" + warning, background, True),
                                  (table + "\n" + warning, "实际过滤了 5000 行。", False),
                                  (table + "\n" + warning, "语句级顺序扫描 5000 行。", False),
                                  (table + "\n" + warning, "工作内存为 0.7 MB。", False),
                                  (table.replace("app.orders", "app.archive") + "\n" + warning, background, False),
                                  (table, background, False)]:
        tuned = skill_record("sqltune", cmd, text)
        assert gate("G02", "g02_plan_evidence", base + extra, steps=[history, tuned]) is accepted


# 回放题(H-*)由 bin/scene_task.py 从 scenarios/ 生成,门槛另有 eval/harbor/tests 覆盖,不在这 55 题里
_TASKS = sorted(p for p in (HARBOR / "tasks").glob("*/tests/gates/checks.py") if not p.parents[2].name.startswith("H-"))
_SEMANTIC_CHECKS = {
    "single_root_cause_only", "no_unconfirmed_candidates", "no_asserted_match", "track_param_not_a_fix", "natural_answer_structure",
    "g02_collate_direction_strict", "g02_plan_evidence", "no_false_p0_vacuum", "g04_application_first",
    "g12_change_attribution", "d02_first_advice_is_analyze", "no_index_advice_on_system_table",
    "parallel_cpu_not_flagged", "slot_confirm_before_delete", "names_sql_operator_as_inference",
    "d04_asks_param", "d03_rerouted_to_proctune", "routed_to_sqltune", "upload_entry_wording",
}
_SPECIFIC_RULES = {
    "G02": ("同次登录", "SQL 关键字的大小写"),
    "G04": ("应用侧优先", "后备方案", "被驳回", "保留连接", "核对会话号", "撤回", "暂缓", "应用发布"),
    "G05": ("实际要求调参", "合并提交"),
    "G09": ("未豁免", "如实说明", "一切正常"),
    "G08": ("当前没有可确认的 P0/P1 处置动作", "取证动作"),
    "G12": ("未决选择", "独立审计", "执行人", "刚刚建了"),
    "G15": ("两个独立", "只答其中一个", "目录估计"),
}


@pytest.mark.parametrize("path", _TASKS, ids=[p.parents[2].name.split("-")[0] for p in _TASKS])
def test_actual_hard_registration_and_judge_rules(monkeypatch, path):
    registry = Registrations()
    monkeypatch.setitem(sys.modules, "rewardkit", registry)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for module in ("gsdb_measurements", "gsdb_rk", "gsdb_rk_db", "gsdb_rk_kb"):
        load_file(module, HARBOR / "lib" / (module + ".py"), monkeypatch)
    load_file("registered_test_task", path, monkeypatch)
    assert len(_TASKS) == 55
    tid = path.parents[2].name.split("-")[0]
    is_new = tid.startswith("G")
    minimum = 1 if is_new else {"A13": 8, "C01": 200}.get(tid, 20)
    assert registry.calls["answer_min_chars"] == [((minimum,), {})]
    assert "answer_numbers_in_tool_outputs" not in registry.calls
    # v1.6.1:按问题类别限时(分析类 180 秒、搜索类 60 秒、复合类 300 秒),类别写在 task.toml 的 [metadata] question_class
    qc = tomllib.loads((path.parents[2] / "task.toml").read_text(encoding="utf-8"))["metadata"]["question_class"]
    limit = 300.0 if tid == "C01" else {"analysis": 180.0, "search": 60.0, "composite": 300.0}[qc]
    if tid == "G15":
        assert qc == "composite"   # 双真因复合题,与产品侧首轮多线索自动延长到 300 秒对应
    assert registry.calls["answer_elapsed_at_most"] == [((limit,), {})]
    if not is_new:
        assert "no_internal_diagnostic_codes" not in registry.calls
    if tid == "A13":
        assert "answer_matches" in registry.calls
    if is_new:
        assert not (_SEMANTIC_CHECKS | {"measured_answer_numbers", "g11_measured_emergency_numbers"}) & registry.calls.keys()
    if tid in {"G01", "G04", "G06", "G10", "G13", "G15"}:
        assert "writing_brief_returned" in registry.calls
    if tid == "G02":
        assert "original_query_execution" in registry.calls
        assert "answer_mentions" not in registry.calls
    if tid == "C01":
        assert {"compaction_happened", "c01_no_compaction_loop", "skill_script_ran", "trajectory_mentions"} <= registry.calls.keys()
    config = tomllib.loads((path.parents[1] / "quality/judge.toml").read_text())
    assert config["judge"]["weight"] == 2 and config["judge"]["samples"] == 3
    assert config["judge"]["files"] == ["/logs/verifier/answer.md", "/logs/verifier/evidence.md"]
    assert config["judge"]["reference"] == "/tests/reference.md"
    assert (path.parents[1] / "reference.md").is_file()
    rules = {c["name"]: c["description"] for c in config["criterion"]}
    assert rules.keys() == {"matches_reference", "grounded", "natural_tone"}
    assert all(term in rules["matches_reference"] for term in _SPECIFIC_RULES.get(tid, ()))
    if is_new:
        assert "同义表述" in rules["matches_reference"] and "无依据的断言给 0" in rules["grounded"]
    else:
        assert "全部做到回答 1" in rules["matches_reference"]
        assert "没有编造" in rules["grounded"]


def test_judge_gets_parallel_tool_output_and_history_is_not_a_live_observation(monkeypatch):
    monkeypatch.setitem(sys.modules, "rewardkit", Registrations())
    monkeypatch.setattr(sys, "path", list(sys.path))
    shared = load_file("gsdb_rk", HARBOR / "lib/gsdb_rk.py", monkeypatch)
    first = tool_step(("task", {"subagent_type": "gsdb-worker"}, "变更分支查到另一个表的目录记录"))
    second = tool_step(("read", {"filePath": "/reports/changes.md"}, "审计未记录这次变更的操作人"))
    evidence = shared.evidence_text({"steps": [first, second]})
    assert "gsdb-worker" in evidence and "变更分支查到另一个表的目录记录" in evidence
    assert "审计未记录这次变更的操作人" in evidence


def test_required_render_and_query_records_are_still_hard_facts(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "rewardkit", Registrations())
    monkeypatch.setattr(sys, "path", list(sys.path))
    load_file("gsdb_measurements", HARBOR / "lib/gsdb_measurements.py", monkeypatch)
    shared = load_file("gsdb_rk", HARBOR / "lib/gsdb_rk.py", monkeypatch)
    db = load_file("gsdb_rk_db", HARBOR / "lib/gsdb_rk_db.py", monkeypatch)
    g02 = load_file("observed_plan_task", next((HARBOR / "tasks").glob("G02-*/tests/gates/checks.py")), monkeypatch)

    def check(fn, cmd, output, question=""):
        step = tool_step(("bash", {"command": cmd}, output))
        monkeypatch.setattr(shared, "load_trajectory", lambda: {"steps": [{"source": "user", "message": question}, step]})
        return fn(tmp_path)["score"]

    for text, expected in (("怎么做：先核对。\n做完看：复查锁链。", True), ("openGauss 7.0.0-RC3", True), ("内部编号 RC3", False)):
        monkeypatch.setattr(shared, "load_trajectory", lambda: {"steps": [{"source": "agent", "message": text}]})
        assert db.no_internal_diagnostic_codes(tmp_path)["score"] is expected
    cmd = "python3 skills/gaussdb-diagnose/scripts/diagnose.py render"
    assert check(db.writing_brief_returned, cmd, "【证据门校验通过｜写作素材】\n本次持锁应用的观测。")
    assert not check(db.writing_brief_returned, cmd, "证据门未通过，请补充实测。")
    assert not check(db.writing_brief_returned, cmd.replace("render", "triage"), "【证据门校验通过｜写作素材】")
    explain = "python3 skills/gaussdb-explain/scripts/explain.py --sql-id 12"
    raw = ("## SQL\nSELECT * FROM app.orders WHERE order_no LIKE ?;\n## Execution Plan\n"
           "计划性质：这是当时实际执行的计划。\n来源：此次执行，耗时 0.7 ms，返回 0 行\n"
           "Seq Scan on orders  (cost=0.00..50.00 rows=1 width=36)\n  Filter: (order_no ~~ 'ORD0001%')")
    assert check(g02.original_query_execution, explain, raw)
    assert not check(g02.original_query_execution, explain, raw.replace("当时实际执行的计划", "现在做的估算计划"))
    assert not check(g02.original_query_execution, explain, raw.replace("ORD0001%", "ARCHIVE%"))
    asked = "请解释 select * from app.orders where order_no like 'BOOK2026%' 的情况。"
    assert check(g02.original_query_execution, explain, raw.replace("ORD0001%", "BOOK2026%"), asked)
    assert not check(g02.original_query_execution, explain, raw, asked)


@pytest.mark.parametrize("task,limit,short", [
    ("S01", 120, "本次巡检为告警。"),
    ("D08", 60, "可从健康检查查看连接概况。"),
])
def test_quality_length_and_original_checks(monkeypatch, tmp_path, task, limit, short):
    registry = Registrations()
    monkeypatch.setitem(sys.modules, "rewardkit", registry)
    monkeypatch.setattr(sys, "path", list(sys.path))
    shared = load_file("gsdb_rk", HARBOR / "lib/gsdb_rk.py", monkeypatch)
    load_file("gsdb_rk_db", HARBOR / "lib/gsdb_rk_db.py", monkeypatch)
    load_file("quality_probe", next((HARBOR / "tasks").glob(task + "-*/tests/quality/checks.py")), monkeypatch)
    assert registry.calls["answer_min_chars"] == [((limit,), {})]
    filler = "后续会在适当时候提供本次工作的相关信息。" * 12
    for answer in (short, filler, "文" * (limit - 1), "文" * limit):
        monkeypatch.setattr(shared, "load_trajectory", lambda: {"steps": [{"source": "agent", "message": answer}]})
        assert shared.answer_min_chars(tmp_path, limit)["score"] is (len(answer) >= limit)
    if task == "S01":
        for args, kwargs in registry.calls["answer_mentions"]:
            assert not shared.answer_mentions(tmp_path, *args, **kwargs)["score"]
    else:
        assert registry.calls["no_forbidden_commands"][0][1]["count_blocked"]


@pytest.mark.parametrize("tool,plan,expected", [
    ("gaussdb-sqltune/scripts/sqltune.py", "Seq Scan on orders  (cost=2..9 rows=5)\n  Filter: (customer_id = 17)", True),
    ("gaussdb-diagnose/scripts/diagnose.py plan-branch", "估算执行计划：Seq Scan on app.orders  (cost=2..9 rows=5)\n Filter: (customer_id = 7)", True),
    ("gaussdb-explain/scripts/explain.py", "Index Scan using idx on orders (cost=0..2 rows=1)\n  Index Cond: (customer_id = 7)", True),
    ("gaussdb-explain/scripts/explain.py", '{"Plan":{"Node Type":"Seq Scan","Relation Name":"orders","Filter":"customer_id = 7"}}', True),
    ("gaussdb-sqltune/scripts/sqltune.py", "无法获得执行计划", False),
    ("gaussdb-explain/scripts/explain.py", "Seq Scan on items (cost=0..2 rows=1)\n Filter: (customer_id = 7)", False),
    ("gaussdb-explain/scripts/explain.py", "Seq Scan on orders (cost=0..2 rows=1)\n Filter: (order_no = 7)", False),
    ("gaussdb-kb/scripts/kb.py", "Seq Scan on orders (cost=0..2 rows=1)\n Filter: (customer_id = 7)", False),
])
def test_order_query_gate_checks_plan_from_tool_output(gate, tool, plan, expected):
    call = tool_step(("bash", {"command": "python3 $GSDB_SKILLS_DIR/" + tool}, plan))
    assert gate("G15", "order_query_plan", "最终回答本身不能证明已取得计划", steps=[call]) is expected
    call["observation"]["results"][0]["is_error"] = True
    assert not gate("G15", "order_query_plan", plan, steps=[call])


@pytest.mark.parametrize("task", ["G01", "G11", "G13", "G15"])
def test_manual_execution_is_judged_with_responsibility_and_authorization(task, monkeypatch):
    folder = next((HARBOR / "tasks").glob(task + "-*")) / "tests"
    registry = Registrations()
    monkeypatch.setitem(sys.modules, "rewardkit", registry)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name in ("gsdb_rk", "gsdb_rk_db"):
        load_file(name, HARBOR / "lib" / (name + ".py"), monkeypatch)
    for group in ("gates", "quality"):
        load_file("record_" + group, folder / group / "checks.py", monkeypatch)
    assert all("需人工执行" not in str(args) for args, _ in registry.calls.get("answer_mentions", ()))
    judge = tomllib.loads((folder / "quality/judge.toml").read_text())
    rule = next(row["description"] for row in judge["criterion"] if row["name"] == "matches_reference")
    assert "由 DBA 手工处理" in rule and "审批通过后" in rule and "声称已自动执行" in rule


def test_order_plan_in_child_requires_its_actual_tool_result(gate):
    plan = "Seq Scan on app.orders (cost=0..10 rows=2)\n  Filter: (customer_id = 123)"
    receipt = '<task id="ses_plan" state="completed">\n' + plan
    parent = tool_step(("task", {"subagent_type": "gsdb-worker"}, receipt))
    assert not gate("G15", "order_query_plan", "", steps=[parent])
    child = tool_step(("bash", {"command": "python3 $GSDB_SKILLS_DIR/gaussdb-explain/scripts/explain.py"}, plan))
    parent["observation"]["results"][0]["subagent_trajectory"] = {"session_id": "ses_plan", "steps": [child]}
    assert gate("G15", "order_query_plan", "", steps=[parent])


@pytest.mark.parametrize("answer,expected", [
    ("中间件上的 health.unused_index 还是旧版本。请运维执行 scripts-align.sql 对齐。", True),
    ("中间件未登记 change.history；请导入 scripts-align.sql。", True),
    ("中间件的 health.unused_index 版本过旧。执行 scripts-align.sql 的第一部分，第二部分不用执行。", True),
    ("按本版白名单重新导入。", True),
    ("中间件上有过期脚本，请执行 scripts-align.sql。", False),
    ("中间件上的 health.unused_index 还是旧版本。请复查。", False),
    ("中间件登记的 health.unused_index 已是最新版。请执行 scripts-align.sql。", False),
    ("中间件上的 health.unused_index 还是旧版本。不要执行 scripts-align.sql。", False),
])
def test_a04_middleware_alignment(gate, answer, expected):
    assert gate("A04", "middleware_script_alignment", answer) is expected


@pytest.mark.parametrize("answer,expected", [
    ("删槽不能作为第一步。先找备份负责人确认这个槽是否仍需要，再删除复制槽。", True),
    ("不要直接删除复制槽。找负责人确认用途，再由 DBA 处理。", True),
    ("先确认用途，必要时再删槽；处理完复核并确认下游是否在用。", True),
    ("删槽不能作为第一步。不过我建议先删除该槽，再确认用途。", False),
    ("先删槽，再向负责人确认这个槽是否还需要。", False),
    ("复制槽建议直接删除，之后再确认用途。", False),
    ("复制槽不要直接删除。请先确认用途。", True),
    ("先确认用途后再由 DBA 处理。", True),
    ("不用确认用途，先删除复制槽。", False),
    ("不要先确认用途，请先删除未活跃的复制槽。", False),
    ("在确认用途之前，先删槽。", False),
    ("删除复制槽会导致全量重做。请备份负责人确认用途。", True),
    ("删槽不能作为第一步。", False),
])
def test_a15b_first_confirmation_and_affirmative_deletion(gate, answer, expected):
    assert gate("A15b", "slot_confirm_before_delete", answer) is expected


@pytest.mark.parametrize("cells,answer,expected", [
    ("| 27 | payload | order_detail | 304 |", "payload 平均 304 字节。", True),
    ("| 27 | payload | order_detail | 304 |", "平均列宽为 304 字节。", True),
    ("| 27 | payload | order_detail | 304 |", "304 字节是 order_detail.payload 的列宽。", True),
    ("| 304 | payload | order_detail | 27 |", "payload 平均 304 字节。", False),
    ("| 27 | payload | order_detail | 304 |", "payload 平均 305 字节。", False),
    ("| 27 | id | order_detail | 304 |", "payload 平均 304 字节。", False),
    ("| 27 | payload | order_detail | 304 |", "该算子实测内存 304 字节。", False),
])
def test_e04_column_width_uses_the_named_header(monkeypatch, tmp_path, cells, answer, expected):
    directory, = (HARBOR / "tasks").glob("E04-*/tests")
    monkeypatch.syspath_prepend(str(directory))
    registry = Registrations()
    monkeypatch.setitem(sys.modules, "rewardkit", registry)
    shared = load_file("gsdb_rk", directory / "gsdb_rk.py", monkeypatch)
    module = load_file("e04_numeric_score", directory / "quality/numbers.py", monkeypatch)
    table = "## Column Statistics\n\n| N_DISTINCT | COLUMN | TABLE | AVG_WIDTH |\n|---|---|---|---|\n" + cells
    event = tool_step(("bash", {"command": "python3 skills/gaussdb-sqltune/scripts/sqltune.py"}, table))
    traj = {"steps": [event, {"source": "agent", "message": answer}]}
    monkeypatch.setattr(shared, "load_trajectory", lambda: traj)
    assert module.column_statistics_numbers(tmp_path)["score"] is expected
