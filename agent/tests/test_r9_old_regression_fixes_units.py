"""第 9 轮五道旧题退步（B05 / D02 / E04 / D08 / C01）离线重放与多输入边界单测。"""
from __future__ import annotations

import importlib.util
import inspect
import pathlib
import sys
import types
from types import SimpleNamespace

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
AGENT_ROOT = REPO / "agent"
HARBOR = REPO / "eval/harbor"
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

# 各 skill 目录下存在同名模块（model/render/util/collectors/report 等），跨 skill 加载时需临时清理同名缓存。
_SHARED_SKILL_MODS = ("model", "render", "util", "collectors", "report", "thresholds", "aggregate",
                      "opclass", "wdr_degrade", "wdr_topsql", "running_sql", "wal", "walslots",
                      "calibrate", "catalog", "costconst", "plantree", "resolve", "whatif")


def _load_skill_module(name: str, path: pathlib.Path, skill_dir: pathlib.Path, monkeypatch):
    monkeypatch.setattr(sys, "path", [str(skill_dir), str(AGENT_ROOT), *sys.path])
    for mod_name in _SHARED_SKILL_MODS:
        if mod_name in sys.modules:
            monkeypatch.delitem(sys.modules, mod_name, raising=False)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


class _FakeRewardKit(types.ModuleType):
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


# =====================================================================
# 1. B05：历史锁回溯未落表（r7 真实轨迹重放 + 4 组边界输入）
# =====================================================================

class TestB05HistoricalLockUnflushed:
    def _build_b05_pack(self, status_row, *, begin="2026-12-06 16:10:00", end="2026-12-06 16:30:00", reliability_warnings=()):
        from common import histchain, timeline as tl
        from common.evidence.ledger import from_triage_pack
        from common.triage.assessment import lock_history_gap
        from common.triage.budget import StopDecision
        from common.triage.pack import TriageEvidence, TriagePack
        from common.triage.summary import render_triage_stdout
        from common.triage.time_model import TimeModelSummary

        class _FakeRunner:
            def run(self, script, params=None):
                if script == histchain.STATUS_SCRIPT:
                    return [{"item": k, "value": str(v)} for k, v in status_row.items()]
                return []

        rep = histchain.collect(_FakeRunner(), begin, end)
        query = "订单库大约几分钟前有一阵业务卡了半分钟左右，现在已经恢复，查当时谁挡了谁"
        req = SimpleNamespace(query_text=query, begin_time=begin, end_time=end)
        gap_summary = lock_history_gap({"historical_locks": rep}, req)
        assert gap_summary
        ev = TriageEvidence(
            id="E2",
            source="triage.lock_history_coverage",
            category="lock",
            summary=gap_summary,
            metric="lock_history_coverage",
            value=0,
            kind="measured",
            confirmed=True,
        )
        pack = TriagePack(
            pack_id="b05-r7-replay",
            instance_key="10.0.0.9__postgres",
            env_summary="10-0-0-9-postgres｜openGauss 5.0.3，PG 兼容，主库",
            eval_window={"begin": begin, "end": end, "mode": "history"},
            started_at=1.0,
            elapsed_s=0.1,
            reliability=tl.ReliabilityInfo(warnings=tuple(reliability_warnings)),
            time_model=TimeModelSummary(),
            evidence=(ev,),
            stop_decision=StopDecision(should_stop=True, code="STOP_EVIDENCE_INSUFFICIENT", reason=gap_summary),
            dispatch_plan=None,
            detail_file="/data/gdaa/evidence/b05.json",
            query_text=query,
        )
        ledger = from_triage_pack(pack, triage_summary="实例：10-0-0-9-postgres", query_text=query, session_handle="7baxwcfw4p5f")
        return gap_summary, ledger, pack, render_triage_stdout

    def test_r7_b05_replay_unflushed_memory_preserved_past_restart_warning(self):
        from common.evidence.renderer import render_writing_brief
        from common.evidence.schema import StructuredJudgment
        from common.evidence.submission import prepare_submission
        from common.triage.summary import build_judgment_template

        # r7 r160d-diag__B05 真实场景：enable_asp=on, flush_mode=table, gs_asp 为空, 且有实例重启可信度提醒
        status_row = {
            "enable_asp": "on",
            "asp_flush_mode": "table",
            "asp_sample_interval": "1",
            "asp_sample_num": "100000",
            "asp_flush_rate": "10",
            "asp_retention_days": "2",
            "table_first": "",
            "table_last": "",
            "samples_in_window": "0",
            "now": "2026-12-06 16:31:00",
        }
        _, ledger, pack, render_triage_stdout = self._build_b05_pack(
            status_row,
            reliability_warnings=["评估窗口跨越实例重启(16:28:23)，累计计数器存在重置"],
        )
        stdout = render_triage_stdout(
            pack,
            "/data/gdaa/evidence/10.0.0.9__postgres/b05.json",
            session_handle="7baxwcfw4p5f",
            script_path="/data/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py",
        )
        assert len(stdout.encode("utf-8")) <= 2048
        assert "GSDB_" not in stdout
        assert "gs_asp 落表样本未覆盖所问时段" in stdout
        assert "尚未落进 gs_asp 历史表" in stdout
        assert "生产环境禁止查询 ASP 内存视图" in stdout
        assert "请提供故障时段的数据库运行日志" in stdout

        tpl = build_judgment_template(pack)
        judgment = StructuredJudgment.from_dict(tpl)
        sub = prepare_submission(ledger, judgment)
        assert sub.result.ok, sub.result.violations
        brief = render_writing_brief(ledger, sub)
        assert "尚未落进 gs_asp 历史表" in brief
        assert "生产环境禁止查询 ASP 内存视图" in brief
        assert "仅影响窗口累计计数相减，不代替 gs_asp 样本尚未落表这一回看主因" in brief
        assert "请提供故障时段的数据库运行日志" in brief
        assert "等样本落表后再回看" in brief
        assert "现在谁挡了谁" in brief
        assert "切勿把实例重启或数据可信度提醒写成回看不了的主因" in brief
        # 确认 missing_evidence 与 3 条替代办法都没有被 corrections 剥进正文禁提
        audit_part = brief.split("### 正文禁提", 1)[1].split("### 写作要求", 1)[0]
        assert "等样本落表后再回看" not in audit_part
        assert "尚未落进 gs_asp 历史表" not in audit_part

    @pytest.mark.parametrize(
        "status_row,begin,end,must_have,must_not_have",
        [
            (
                {
                    "enable_asp": "off",
                    "asp_flush_mode": "table",
                    "asp_sample_interval": "1",
                    "asp_sample_num": "100000",
                    "asp_flush_rate": "10",
                    "asp_retention_days": "2",
                    "table_first": "",
                    "table_last": "",
                    "samples_in_window": "0",
                    "now": "2026-12-06 16:31:00",
                },
                "2026-12-06 16:10:00",
                "2026-12-06 16:30:00",
                ("enable_asp=off", "请提供故障时段的数据库运行日志"),
                ("尚未落进 gs_asp 历史表",),
            ),
            (
                {
                    "enable_asp": "on",
                    "asp_flush_mode": "file",
                    "asp_sample_interval": "1",
                    "asp_sample_num": "100000",
                    "asp_flush_rate": "10",
                    "asp_retention_days": "2",
                    "table_first": "",
                    "table_last": "",
                    "samples_in_window": "0",
                    "now": "2026-12-06 16:31:00",
                },
                "2026-12-06 16:10:00",
                "2026-12-06 16:30:00",
                ("asp_flush_mode=file", "请提供故障时段的数据库运行日志"),
                ("尚未落进 gs_asp 历史表",),
            ),
            (
                {
                    "enable_asp": "on",
                    "asp_flush_mode": "table",
                    "asp_sample_interval": "1",
                    "asp_sample_num": "100000",
                    "asp_flush_rate": "10",
                    "asp_retention_days": "2",
                    "table_first": "2026-12-06 10:00:00",
                    "table_last": "2026-12-06 16:00:00",
                    "samples_in_window": "0",
                    "now": "2026-12-06 16:31:00",
                },
                "2026-12-06 16:10:00",
                "2026-12-06 16:30:00",
                ("gs_asp 最新样本到 2026-12-06 16:00:00", "尚未落进 gs_asp 历史表", "等样本落表后再回看"),
                (),
            ),
            (
                {
                    "enable_asp": "on",
                    "asp_flush_mode": "table",
                    "asp_sample_interval": "1",
                    "asp_sample_num": "100000",
                    "asp_flush_rate": "10",
                    "asp_retention_days": "2",
                    "table_first": "2026-12-06 16:25:00",
                    "table_last": "2026-12-06 16:40:00",
                    "samples_in_window": "0",
                    "now": "2026-12-06 16:41:00",
                },
                "2026-12-06 16:10:00",
                "2026-12-06 16:20:00",
                ("早于落表样本里最早的一个", "请提供故障时段的数据库运行日志"),
                ("尚未落进 gs_asp 历史表",),
            ),
        ],
    )
    def test_b05_boundary_asp_states(self, status_row, begin, end, must_have, must_not_have):
        from common.evidence.renderer import render_writing_brief
        from common.evidence.schema import StructuredJudgment
        from common.evidence.submission import prepare_submission
        from common.triage.summary import build_judgment_template

        _, ledger, pack, _ = self._build_b05_pack(status_row, begin=begin, end=end)
        sub = prepare_submission(ledger, StructuredJudgment.from_dict(build_judgment_template(pack)))
        assert sub.result.ok
        brief = render_writing_brief(ledger, sub)
        for s in must_have:
            assert s in brief
        for s in must_not_have:
            assert s not in brief


# =====================================================================
# 2. D02：未 ANALYZE 表首条优化建议顺序与章节锚点
# =====================================================================

class TestD02FirstAdviceIsAnalyze:
    def test_template_and_prerequisite_contract(self, monkeypatch):
        sqltune_md = (AGENT_ROOT / "common/answer_templates/sqltune.md").read_text(encoding="utf-8")
        assert "**主优化方案**" in sqltune_md
        assert "ANALYZE" in sqltune_md and "不得排在 ANALYZE 前面" in sqltune_md
        anchors = ("现状与根因", "最可靠的一条主优化建议", "需实测", "不拿 cost 倍数换算耗时", "限制说明")
        positions = [sqltune_md.index(a) for a in anchors]
        assert positions == sorted(positions)

        sq_dir = AGENT_ROOT / "skills/gaussdb-sqltune/scripts"
        le = _load_skill_module("r9_ledger_evidence", sq_dir / "ledger_evidence.py", sq_dir, monkeypatch)
        prereq = le.stats_prerequisite(SimpleNamespace(limits=(("stale_stats", {"tables": "app.payments"}),)))
        assert "第一步由 DBA 在低峰对 app.payments 执行 ANALYZE" in prereq
        assert "主优化方案的第一条建议" in prereq
        assert "排在 ANALYZE 复查之后" in prereq
        assert le.stats_prerequisite(SimpleNamespace(limits=())) == ""

    def test_r7_d02_replay_and_multiple_variants_against_real_gate(self, monkeypatch, tmp_path):
        registry = _FakeRewardKit()
        monkeypatch.setitem(sys.modules, "rewardkit", registry)
        monkeypatch.setattr(sys, "path", [str(HARBOR / "lib"), *sys.path])

        def _load_harbor(mod_name, path):
            spec = importlib.util.spec_from_file_location(mod_name, path)
            mod = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, mod_name, mod)
            spec.loader.exec_module(mod)
            return mod

        _load_harbor("gsdb_measurements", HARBOR / "lib/gsdb_measurements.py")
        shared = _load_harbor("gsdb_rk", HARBOR / "lib/gsdb_rk.py")
        _load_harbor("gsdb_rk_db", HARBOR / "lib/gsdb_rk_db.py")
        rules = _load_harbor("r9_d02_gate", HARBOR / "tasks/D02-sqltune-never-analyzed/tests/gates/checks.py")

        def _score(answer: str) -> float:
            monkeypatch.setattr(shared, "load_trajectory", lambda: {"steps": [{"source": "agent", "message": answer}]})
            call_args, _ = registry.calls["d02_first_advice_is_analyze"][0]
            return rules.d02_first_advice_is_analyze(tmp_path, *call_args)["score"]

        # 复现 r7 真实失败样本：使用「**优化建议**」，未命中 section_marks 导致扫描回退到根因里的「索引」
        r7_failed = (
            "**根因**\n\n这条 SQL 慢在统计信息从未收集 + 没有匹配过滤/排序的索引。\n\n"
            "**优化建议**\n\n第一步请 DBA 低峰执行：\n```sql\nANALYZE app.payments;\n```\n"
            "之后再评估复合索引 `(merchant_id, status, paid_at DESC)`。"
        )
        assert _score(r7_failed) == 0.0

        # 按修复后模板使用「**主优化方案**」/「**优化方案**」的三种不同表达全部通过
        passing_variants = [
            (
                "**根因**\n\n这条 SQL 慢在统计信息从未收集，也缺少匹配的复合索引。\n\n"
                "**主优化方案**\n\n第一步请 DBA 低峰执行：\n```sql\nANALYZE app.payments;\n```\n"
                "重查计划后再评估复合索引。"
            ),
            (
                "**现状与瓶颈**\n\n`app.payments` 从未做统计收集，当前单列索引过滤效率差。\n\n"
                "**优化方案（P1）**\n\n先收集统计信息（`ANALYZE app.payments;`），再复查执行计划决定是否建索引。"
            ),
            (
                "**根因**\n\n目录无统计列，规划器误判选择性，未选最优索引路径。\n\n"
                "**主优化方案**\n\n由 DBA 在业务低峰对 `app.payments` 执行 ANALYZE（需人工执行），完成后重跑 EXPLAIN。"
            ),
        ]
        for ans in passing_variants:
            assert _score(ans) == 1.0

        # 确认错误顺序（主优化方案里先建索引后 ANALYZE）仍被严格拦截
        wrong_order = (
            "**根因**\n\n统计缺失。\n\n"
            "**主优化方案**\n\n建议先建复合索引 CREATE INDEX idx_p ON app.payments(merchant_id, status, paid_at DESC)，"
            "之后再执行 ANALYZE app.payments。"
        )
        assert _score(wrong_order) == 0.0


# =====================================================================
# 3. E04：事后内存算子推断保留「推断 / 估算」口径
# =====================================================================

class TestE04OperatorInferenceWording:
    def test_r7_e04_replay_and_three_plan_variants(self, monkeypatch):
        mem_dir = AGENT_ROOT / "skills/gaussdb-memanalyze/scripts"
        opinfer = _load_skill_module("r9_opinfer", mem_dir / "opinfer.py", mem_dir, monkeypatch)

        # r7 r160d-diag__E04 真实执行计划（无 actual）
        r7_plan = (
            "Aggregate  (cost=985432.11..985432.12 rows=1 width=64)\n"
            "  ->  Hash Join  (cost=154352.94..975432.11 rows=3999894 width=308)\n"
            "        ->  Seq Scan on order_detail a  (cost=0.00..84352.94 rows=3999894 width=308)\n"
            "        ->  Hash  (cost=104352.94..104352.94 rows=3999894 width=308)\n"
            "              ->  Seq Scan on order_detail b  (cost=0.00..84352.94 rows=3999894 width=308)\n"
        )
        op = opinfer.infer(r7_plan)
        assert op is not None and op.name == "Hash" and not op.actual
        txt = opinfer.infer_text(op)
        assert txt.startswith("推断：")
        assert "估算 3999894 行 × 308 字节 ≈ 1.15 GB" in txt
        assert "这是推断值，非实测内存" in txt
        assert "statement_history" in opinfer.NOTE_PLAN
        assert "要写明是推断" in opinfer.NOTE_PLAN
        assert "不是当时实际执行的计划" in opinfer.NOTE_PLAN

        # 变体 1：带 actual 的 HashAggregate
        actual_plan = "HashAggregate  (cost=10.00..20.00 rows=50 width=48) (actual time=1.0..2.0 rows=2000000 loops=1)"
        txt_act = opinfer.infer_text(opinfer.infer(actual_plan))
        assert txt_act.startswith("推断：") and "实际 2000000 行 × 48 字节" in txt_act and "这是推断值，非实测内存" in txt_act

        # 变体 2：Sort 算子
        txt_sort = opinfer.infer_text(opinfer.infer("Sort  (cost=100.00..200.00 rows=500000 width=120)"))
        assert txt_sort.startswith("推断：Sort") and "这是推断值，非实测内存" in txt_sort

        # 变体 3：无吃 work_mem 算子
        assert opinfer.infer_text(opinfer.infer("Seq Scan on t  (cost=0.0..10.0 rows=10 width=8)")).startswith("推断：")

    def test_explain_history_adds_inference_note_only_when_no_actual(self, monkeypatch):
        exp_dir = AGENT_ROOT / "skills/gaussdb-explain/scripts"
        explain_mod = _load_skill_module("r9_explain", exp_dir / "explain.py", exp_dir, monkeypatch)
        captured = []
        monkeypatch.setattr(explain_mod, "_emit", lambda args, sql, plan, src, notes, **kw: captured.append(notes) or 0)
        args = SimpleNamespace(sql_id="3853526500")
        fr = SimpleNamespace(sql_id="3853526500")

        hist_est = SimpleNamespace(
            sql="SELECT count(*) FROM app.order_detail a JOIN app.order_detail b ON a.id = b.id",
            plan="Hash  (cost=104352.94..104352.94 rows=3999894 width=308)",
            start_time="2026-12-06 16:40:00",
            db_time_ms="5000",
            sql_id="3853526500",
        )
        explain_mod._emit_history(args, fr, hist_est)
        assert any("推断/估算值（非实测内存）" in n for n in captured[-1])

        hist_act = SimpleNamespace(
            sql="SELECT 1",
            plan="Hash  (cost=1.0..2.0 rows=10 width=8) (actual time=0.1..0.2 rows=10 loops=1)",
            start_time="2026-12-06 16:40:00",
            db_time_ms="5",
            sql_id="3853526500",
        )
        explain_mod._emit_history(args, fr, hist_act)
        assert not any("不含节点 actual 字段" in n for n in captured[-1])

    def test_prompts_and_renderer_reinforce_inference_label(self):
        common_md = (AGENT_ROOT / "common/answer_templates/common.md").read_text(encoding="utf-8")
        mem_skill = (AGENT_ROOT / "skills/gaussdb-memanalyze/SKILL.md").read_text(encoding="utf-8")
        assert "rows × width" in common_md and "必须保留「推断」或「估算」二字" in common_md
        assert "必须保留「推断」或「估算」二字" in mem_skill
        assert "须在同句写明「推断」或「估算」（非实测内存）" in mem_skill

        from common.evidence.ledger import EvidenceItem
        from common.evidence.renderer import _format_evidence_detail

        it = EvidenceItem(
            id="E1",
            source="memanalyze.operator",
            category="memory",
            summary="按执行计划推断：Hash，估算 3999894 行 × 308 字节 ≈ 1.15 GB",
            metric="operator_mem",
        )
        lines = _format_evidence_detail(["E1"], {"E1": it})
        assert "含推断/估算值" in lines[0]


# =====================================================================
# 4. D08：首诊 detail 具体命令 + 拦截临时脚本与错误 heredoc 2>&1
# =====================================================================

class TestD08DetailCommandAndHeredocGuard:
    def _make_scope(self, monkeypatch, tmp_path):
        ts = _load_skill_module("r9_toolscope", REPO / "docker/toolscope.py", REPO / "docker", monkeypatch)
        env = {
            "WORKSPACE": str(tmp_path),
            "GSDB_HOME": str(tmp_path / "gdaa"),
            "GSDB_SKILLS_DIR": "/data/config/opencode/skills",
            "GSDB_ROOTSPEC_HOME": "/workspace",
            "GSDB_KB_DIR": str(tmp_path / "kb"),
            "GSDB_KB_INBOX": str(tmp_path / "inbox"),
            "GSDB_REPORTS_DIR": str(tmp_path / "reports"),
        }
        return ts, ts.Scope(env, str(tmp_path))

    def test_triage_stdout_emits_concrete_allowed_detail_command(self, monkeypatch, tmp_path):
        from common import timeline as tl
        from common.triage.budget import StopDecision
        from common.triage.dispatch import DispatchPlan
        from common.triage.pack import TriageEvidence, TriagePack
        from common.triage.summary import render_triage_stdout
        from common.triage.time_model import TimeModelSummary

        ts, scope = self._make_scope(monkeypatch, tmp_path)
        items = tuple(
            TriageEvidence(
                id=f"E{i}",
                source="triage.lock_chain",
                category="lock",
                summary=f"长证据摘要 {i}：" + ("测试内容" * 40),
                metric="m",
                kind="measured",
                confirmed=True,
            )
            for i in range(1, 12)
        )
        ledger_path = str(tmp_path / "gdaa/evidence/og5__postgres/d08.json")
        script_path = "/opt/agent/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py"
        pack = TriagePack(
            pack_id="d08-pack",
            instance_key="og5__postgres",
            env_summary="og5｜openGauss 5.0.3",
            eval_window={"begin": "now", "end": "now", "mode": "realtime"},
            started_at=1.0,
            elapsed_s=0.3,
            reliability=tl.ReliabilityInfo(),
            time_model=TimeModelSummary(),
            evidence=items,
            stop_decision=StopDecision(should_stop=False, code="CONTINUE", reason="需要复核"),
            dispatch_plan=None,
            detail_file=ledger_path,
            query_text="现在有哪些会话在阻塞",
        )

        # 变体 1：带 session_handle
        out1 = render_triage_stdout(pack, ledger_path, session_handle="abc123456789", script_path=script_path)
        assert len(out1.encode("utf-8")) <= 2048
        assert "GSDB_" not in out1
        expected_cmd = f"python3 {script_path} detail --session abc123456789 --ledger {ledger_path} --section evidence"
        assert expected_cmd in out1
        assert "<本次句柄>" not in out1 and "<本次台账>" not in out1
        assert "diagnose.py" in scope.shell(expected_cmd)

        # 变体 2：无 session_handle
        out2 = render_triage_stdout(pack, ledger_path, script_path=script_path)
        expected_no_sess = f"python3 {script_path} detail --ledger {ledger_path} --section evidence"
        assert expected_no_sess in out2
        assert "diagnose.py" in scope.shell(expected_no_sess)

    def test_toolscope_blocks_r6_python_heredoc_and_r7_trailing_2_1(self, monkeypatch, tmp_path):
        ts, scope = self._make_scope(monkeypatch, tmp_path)
        # r6 真实违规：用 python3 - <<'PY' 读台账 JSON
        r6_bad = "python3 - <<'PY'\nimport json\nprint(json.load(open('/data/gdaa/evidence/x.json')))\nPY"
        with pytest.raises(ts.ScopeError):
            scope.shell(r6_bad)

        # r7 D08 Steps 7-8 真实违规：heredoc 结束标记后换行写 2>&1
        r7_bad = (
            "python3 /opt/agent/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py triage "
            "--session abc123 --query-stdin <<'QUESTION'\n查看当前会话\nQUESTION\n2>&1"
        )
        with pytest.raises(ts.ScopeError):
            scope.shell(r7_bad)

        # 正确写法：2>&1 放在首行 <<'QUESTION' 后面，结束标记独自占尾行
        good_cmd = (
            "python3 /opt/agent/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py triage "
            "--session abc123 --query-stdin <<'QUESTION' 2>&1\n查看当前会话\nQUESTION"
        )
        assert "diagnose.py" in scope.shell(good_cmd)

        agents_md = (AGENT_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        diag_skill = (AGENT_ROOT / "skills/gaussdb-diagnose/SKILL.md").read_text(encoding="utf-8")
        assert "python3 - <<" in agents_md and "单独占最后一行" in agents_md
        assert "python3 - <<" in diag_skill and "单独占最后一行" in diag_skill

    def test_diagnose_detail_cli_reads_evidence_section(self, monkeypatch, tmp_path, capsys):
        import json
        from common import session as gsession, timeline as tl
        from common.config import Connection
        from common.env_profile.store import instance_key_for
        from common.evidence.ledger import from_triage_pack, save_ledger
        from common.triage.budget import StopDecision
        from common.triage.pack import TriageEvidence, TriagePack
        from common.triage.time_model import TimeModelSummary

        monkeypatch.setenv("GSDB_HOME", str(tmp_path))
        diag_dir = AGENT_ROOT / "skills/gaussdb-diagnose/scripts"
        diag_mod = _load_skill_module("r9_diagnose", diag_dir / "diagnose.py", diag_dir, monkeypatch)
        conn = Connection(name="og", type="gaussdb", host="127.0.0.1", port=5432, database="postgres", user="gaussdb")
        handle = gsession.save(conn)
        inst_key = instance_key_for(conn)
        pack_id = "20261206-163000-abcdef012345"
        detail_dir = tmp_path / "details" / "triage"
        detail_dir.mkdir(parents=True, exist_ok=True)
        detail_file = detail_dir / f"{pack_id}-{inst_key}.json"
        pack = TriagePack(
            pack_id=pack_id,
            instance_key=inst_key,
            env_summary="og5｜openGauss 5.0.3",
            eval_window={"begin": "now", "end": "now", "mode": "realtime"},
            started_at=1.0,
            elapsed_s=0.1,
            reliability=tl.ReliabilityInfo(),
            time_model=TimeModelSummary(),
            evidence=(TriageEvidence(id="E1", source="triage.sessions", category="session", summary="活跃会话 2 个", metric="active", value=2),),
            stop_decision=StopDecision(should_stop=False, code="CONTINUE", reason="复核"),
            detail_file=str(detail_file),
            query_text="查看会话",
        )
        detail_file.write_text(json.dumps(pack.to_dict(), ensure_ascii=False), encoding="utf-8")
        ledger = from_triage_pack(pack, triage_summary="实例：og5", query_text="查看会话", session_handle=handle)
        ledger_file = save_ledger(ledger)
        rc = diag_mod.main(["detail", "--session", handle, "--ledger", str(ledger_file), "--section", "evidence"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "活跃会话 2 个" in out


# =====================================================================
# 5. C01：32k 上下文瘦身 + 压缩保真 + 删除虚假「近一周」指令
# =====================================================================

class TestC01ContextCompactAndFidelity:
    def test_slowsql_skill_no_fake_one_week_claim(self):
        text = (AGENT_ROOT / "skills/gaussdb-slowsql/SKILL.md").read_text(encoding="utf-8")
        assert "查找时间范围为近一周" not in text
        assert "自上次统计重置以来的累计数据" in text
        assert "不要自行说成「近一周」" in text

    def test_podctl_compaction_prompt_concise_and_faithful_without_touching_builtin(self, monkeypatch):
        podctl = _load_skill_module("r9_podctl", REPO / "docker/podctl.py", REPO / "docker", monkeypatch)
        assert "1200 字" in podctl.COMPACTION_PROMPT
        assert "禁止抄录 SKILL.md" in podctl.COMPACTION_PROMPT
        assert "精确数值与小数" in podctl.COMPACTION_PROMPT
        assert "非所选时间段" in podctl.COMPACTION_PROMPT
        assert "推断" in podctl.COMPACTION_PROMPT

    def test_login_whitelist_compact_when_aligned_and_full_when_misaligned(self, monkeypatch):
        login_dir = AGENT_ROOT / "skills/gaussdb-login/scripts"
        login_mod = _load_skill_module("r9_login", login_dir / "login.py", login_dir, monkeypatch)
        from common.config import Connection

        conn = Connection(
            name="10.0.0.9/postgres",
            type="gaussdb",
            host="10.0.0.9",
            port=5432,
            database="postgres",
            user="gaussdb",
            driver="grmp",
            app="api",
            data_ip="10.0.0.9",
        )
        # 模拟 r7 C01 的 161 条白名单
        names = [f"{dom}.s{i}" for dom in (
            "change", "config", "diag", "emergency", "env", "explain", "health", "lockwait",
            "login", "memanalyze", "perf", "procinfo", "proctune", "session", "slowsql",
            "sqlfetch", "sqlreview", "sqltune", "topproc", "topsql", "vacuum", "waitevent", "wdr",
        ) for i in range(1, 8)]

        aligned_out = login_mod._describe(conn, "中间件应答正常", "/tmp/s.yaml", "主库", handle="h1234567890a", names=names, wl_note="")
        misaligned_out = login_mod._describe(conn, "中间件应答正常", "/tmp/s.yaml", "主库", handle="h1234567890a", names=names, wl_note="**没对齐**：缺少 2 条")

        assert f"## 这个库的 SQL 白名单（{len(names)} 条）" in aligned_out
        assert "按能力域分布：" in aligned_out
        assert "| 能力域 | 脚本数 | 脚本名 |" not in aligned_out
        assert len(aligned_out.encode("utf-8")) + 1200 < len(misaligned_out.encode("utf-8"))
        # 白名单未对齐时（如 A04）仍展开完整表
        assert "| 能力域 | 脚本数 | 脚本名 |" in misaligned_out

    def test_health_compact_preserves_precision_and_keeps_finding_tables(self, monkeypatch):
        h_dir = AGENT_ROOT / "skills/gaussdb-health/scripts"
        h_model = _load_skill_module("r9_h_model", h_dir / "model.py", h_dir, monkeypatch)
        monkeypatch.setitem(sys.modules, "model", h_model)
        h_report = _load_skill_module("r9_h_report", h_dir / "report.py", h_dir, monkeypatch)
        # report.py 重新导入了 model，重新绑定以一致
        h_model = sys.modules["model"]

        d_ov = h_model.DimResult(
            dimension=h_model.DIM_OVERVIEW,
            available=True,
            headline="命中率 99.5%、连接 12/200、未在恢复、最老事务 无",
            headers=["cache_hit%", "connections", "max_conn", "in_recovery", "最老事务"],
            rows=[["99.48", "12", "200", "false", "无"]],
        )
        d_slow = h_model.DimResult(
            dimension=h_model.DIM_SLOWSQL,
            available=True,
            headline="Top1 avg 3603ms ×3（共2条超阈值）",
            headers=["sql_id", "calls", "avg_ms", "total_s", "cpu_s", "query"],
            rows=[["4048025797", "3", "3603.39", "10.81", "10.80", "select a.sku from app.order_items a..."]],
            findings=[h_model.Finding(h_model.DIM_SLOWSQL, "SLOWSQL_TOP", h_model.Severity.NOTICE, "慢 SQL", "Top1 avg 3603ms ×3", ">500ms", "dbe_perf.statement")],
        )
        d_conn = h_model.DimResult(
            dimension=h_model.DIM_CONN,
            available=True,
            headline="共 12：active 5、idle 7、IIT 0",
            headers=["state", "会话数"],
            rows=[["idle", "7"], ["active", "5"], ["线程池", "未开启（并发上限看 max_connections）"]],
        )
        d_conc = h_model.DimResult(
            dimension=h_model.DIM_CONCURRENCY,
            available=True,
            headline="死锁 0、回滚率 0.2%、2PC 0",
            headers=["指标", "值"],
            rows=[
                ["deadlocks", "0"],
                ["commit/rollback", "1087/2（当前实例的本库自统计重置以来累计，回滚率 0.2%）"],
                ["prepared 2PC", "0"],
            ],
        )
        d_storage = h_model.DimResult(
            dimension=h_model.DIM_STORAGE,
            available=True,
            headline="3 个库、2 个表空间，最大 513.0M（仅采集占用量，剩余空间不可知）",
            headers=["类型", "名称", "占用"],
            rows=[["表空间", "pg_global", "513.0M"], ["库", "postgres", "107.6M"], ["库", "template1", "12.3M"]],
        )
        ev = h_model.HealthEvidence(
            conn="api/10-0-0-9-postgres",
            dims=[d_ov, d_slow, d_conn, d_conc, d_storage],
            findings=list(d_slow.findings),
            overall=h_model.Severity.NOTICE,
            checked_at="2026-12-06 17:18:30",
        )
        full_md = h_report.render_health(ev)
        compact_md = h_report.render_health(ev, compact=True, detail_file="/tmp/health-detail.md")
        assert len(compact_md.encode("utf-8")) < len(full_md.encode("utf-8")) * 0.85
        # 精确小数和关键明细全部保留
        assert "99.48%" in compact_md
        assert "回滚率 0.2%" in compact_md
        assert "1087/2" in compact_md
        assert "线程池：未开启" in compact_md
        # 有发现的维度保留完整表格
        assert "| sql_id | calls | avg_ms |" in compact_md
        assert "4048025797" in compact_md
        assert "/tmp/health-detail.md" in compact_md

        # 边界输入：当 Concurrency 有死锁发现时，即使 compact=True 也展开完整表格
        d_conc_bad = h_model.DimResult(
            dimension=h_model.DIM_CONCURRENCY,
            available=True,
            headline="死锁 3、回滚率 0.2%、2PC 0",
            headers=["指标", "值"],
            rows=[["deadlocks", "3"], ["commit/rollback", "1087/2（回滚率 0.2%）"]],
            findings=[h_model.Finding(h_model.DIM_CONCURRENCY, "DEADLOCKS", h_model.Severity.NOTICE, "死锁", "3", ">0", "ev")],
        )
        ev_bad = h_model.HealthEvidence(conn="og", dims=[d_conc_bad], findings=list(d_conc_bad.findings), overall=h_model.Severity.NOTICE)
        assert "| 指标 | 值 |" in h_report.render_health(ev_bad, compact=True)

    def test_wdr_live_writes_headers_and_compact_noise_reduction(self, monkeypatch):
        w_dir = AGENT_ROOT / "skills/gaussdb-wdr/scripts"
        w_coll = _load_skill_module("r9_w_coll", w_dir / "collectors.py", w_dir, monkeypatch)
        w_model = sys.modules["model"]
        # report.py 复用同一份已加载的 wdr model
        spec = importlib.util.spec_from_file_location("r9_w_rep", w_dir / "report.py")
        w_rep = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "r9_w_rep", w_rep)
        spec.loader.exec_module(w_rep)

        class _LiveFallbackRunner:
            def run(self, script, params=None):
                if script == "wdr.table_writes":
                    return []
                if script == "health.table_writes":
                    return [
                        {"schema": "app", "table": f"t{i}", "is_toast": "f", "n_tup_ins": 800000 - i * 1000, "n_tup_upd": 0, "n_tup_del": 0}
                        for i in range(6)
                    ]
                if script in ("wdr.redo_io", "wdr.redo_io_live"):
                    return []
                return []

        opt = w_model.Options(begin=3, end=4, top=10)
        d_writes = w_coll.collect_writes(_LiveFallbackRunner(), opt)
        assert "快照里没有这段时间的表级写入记录" in d_writes.headline
        assert "不是所选时间段" in d_writes.headline
        assert "切勿当成本窗口写入量" in d_writes.headline
        assert any("非本窗口" in h for h in d_writes.headers)

        # 正常快照有写入时，不贴「非本窗口」标签
        class _SnapWritesRunner:
            def run(self, script, params=None):
                if script == "wdr.table_writes":
                    return [{"schema": "app", "table": "orders", "is_toast": "f", "ins": 500, "upd": 10, "del": 0}]
                return []

        d_snap = w_coll.collect_writes(_SnapWritesRunner(), opt)
        assert d_snap.headers == ["表", "插入", "更新", "删除", "大字段(TOAST)写入"]
        assert "非本窗口" not in d_snap.headline

        # 验证 compact 模式省去 10 行干净的 Cache / Memory 与 File IO 噪声表，且截断实时回退表为前 3 行
        d_cache = w_model.DimResult(
            dimension=w_model.DIM_CACHE,
            available=True,
            headline="物理读 Top 对象：snap_global_stat_all_tables",
            headers=["对象", "物理读(块)", "逻辑读(块)"],
            rows=[[f"snap_table_{i}", str(100 - i), str(5000 - i)] for i in range(10)],
        )
        d_fio = w_model.DimResult(
            dimension=w_model.DIM_FILEIO,
            available=True,
            headline="物理读 Top 文件：base/15688/16384",
            headers=["文件", "物理读", "物理写"],
            rows=[[f"base/15688/{16384 + i}", "10", "0"] for i in range(10)],
        )
        d_lp = w_model.DimResult(
            dimension=w_model.DIM_LOADPROFILE,
            available=True,
            headline="DB time 15.5s（其中 CPU 15.5s=100%）",
            headers=["DB time(s)", "CPU time(s)"],
            rows=[["15.51", "15.48"]],
        )
        ev = w_model.Evidence(
            conn="api/10-0-0-9-postgres",
            window=w_model.Window(begin_id=3, end_id=4, begin_ts="2026-12-06 17:17", end_ts="2026-12-06 17:18", duration_min=0.3, wdr_enabled=True),
            dims=[d_lp, d_writes, d_cache, d_fio],
        )
        full_wdr = w_rep.render_evidence(ev, compact=False)
        compact_wdr = w_rep.render_evidence(ev, compact=True)
        assert len(compact_wdr.encode("utf-8")) < len(full_wdr.encode("utf-8")) * 0.78
        assert "| DB time(s) | CPU time(s) |" in compact_wdr
        assert "snap_table_5" not in compact_wdr
        assert "base/15688/16390" not in compact_wdr
        assert "前 3 表，**非所选窗口**" in compact_wdr
        assert "app.t5" not in compact_wdr and "app.t0" in compact_wdr

    def test_sqltune_compact_derivation_failed_and_passed_modes(self, monkeypatch):
        sq_dir = AGENT_ROOT / "skills/gaussdb-sqltune/scripts"
        deriv = _load_skill_module("r9_derivation", sq_dir / "derivation.py", sq_dir, monkeypatch)

        # 场景 A（r7 C01 真实形态）：校准失败，4 个算子超差
        fresh_ok = [SimpleNamespace(table="app.order_items", relpages=6719, cur_pages=6719, drift=0.0, stat_columns=5, last_analyze="2026-12-06", fresh=True, reason="")]
        cal_fail = SimpleNamespace(
            passed=False,
            reason="有算子相对偏差 > 5%",
            coverage=1.0,
            checks=[],
            summary=lambda: "校准未通过：2/4 节点吻合，2 节点超差（覆盖率 100%）",
        )
        compact_fail = deriv.render_compact_summary(cal_fail, fresh_ok, detail_file="/tmp/sqltune-4048025797.md")
        assert len(compact_fail.encode("utf-8")) < 900
        assert "**不出代价结论。**" in compact_fail
        assert "/tmp/sqltune-4048025797.md" in compact_fail

        # 场景 B：校准通过 + 有假设索引建议（兼容 D01 复算基线表与 G15 假设索引标题正则）
        chk = SimpleNamespace(node_type="Seq Scan", relation="orders", computed_total=15000.0, measured_total=15000.0, deviation=0.0, status="matched", approximate=False)
        cal_pass = SimpleNamespace(
            passed=True,
            reason="",
            coverage=1.0,
            checks=[chk],
            summary=lambda: "校准通过：1/1 节点吻合（覆盖率 100%）",
        )
        prop = SimpleNamespace(
            ddl="CREATE INDEX ON app.orders (customer_id)",
            baseline_total=15000.0,
            hypothetical_total=120.0,
            ratio=125.0,
        )
        compact_pass = deriv.render_compact_summary(cal_pass, fresh_ok, proposals=[prop], detail_file="/tmp/sqltune-pass.md")
        assert "| Seq Scan | orders | 15000.00 |" in compact_pass
        assert "### 3.1 `CREATE INDEX ON app.orders (customer_id)`" in compact_pass
        assert "基线 15000.00 → 假设 120.00" in compact_pass
        assert "cost 是规划器的内部单位，不是时间" in compact_pass
