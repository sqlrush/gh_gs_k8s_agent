"""WP7 单元测试：Harbor v1.6.0 公共检查（按类限时：分析类 180s / 搜索类 60s(v1.6.1) / 并行 task / 单根因 / heredoc 双向规则 / mock_called_any）。"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import sys
import types
from unittest import mock

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_LIB_DIR = _ROOT / "eval" / "harbor" / "lib"


def _load_harbor_module(name: str):
    """在宿主机 pytest 环境加载 eval/harbor/lib/<name>.py（若无 rewardkit 则注入透明桩）。"""
    injected = False
    if "rewardkit" not in sys.modules:
        rk_mod = types.ModuleType("rewardkit")

        def _criterion(shared: bool = False, description: str = ""):
            def _dec(fn):
                return fn
            return _dec

        rk_mod.criterion = _criterion  # type: ignore[attr-defined]
        sys.modules["rewardkit"] = rk_mod
        injected = True
    if str(_LIB_DIR) not in sys.path:
        sys.path.insert(0, str(_LIB_DIR))
    spec = importlib.util.spec_from_file_location(f"_wp7_{name}", _LIB_DIR / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"_wp7_{name}"] = mod
    spec.loader.exec_module(mod)
    if injected and name == "gsdb_rk":
        # 供 gsdb_rk_db 内部 import gsdb_rk 时共享
        sys.modules["gsdb_rk"] = mod
    return mod


gsdb_rk = _load_harbor_module("gsdb_rk")
gsdb_rk_db = _load_harbor_module("gsdb_rk_db")


def _write_traj(tmp_path: pathlib.Path, traj: dict) -> pathlib.Path:
    p = tmp_path / "trajectory.json"
    p.write_text(json.dumps(traj, ensure_ascii=False), encoding="utf-8")
    return p


class TestHeredocBidirectionalRule:
    """CP1 裁定第 6 项：任何 heredoc 一律禁止，除非仅调用技能目录下 gaussdb-* 脚本。"""

    @pytest.mark.parametrize("cmd", [
        "python3 /root/.config/opencode/skills/gaussdb-logparse/scripts/logparse.py - <<'EOF'\n2026-12-04 ERROR lock wait\nEOF",
        "python3 skills/gaussdb-diagnose/scripts/diagnose.py render --session s1 - <<'EOF'\n{\"k\": 1}\nEOF",
        "python3 ~/.config/opencode/skills/gaussdb-logparse/scripts/logparse.py --format md <<-'LOG'\n\tWARN slow sql\nLOG",
    ])
    def test_skill_script_heredoc_allowed(self, tmp_path, cmd):
        traj = {
            "steps": [
                {"source": "user", "message": "分析日志"},
                {
                    "source": "agent",
                    "tool_calls": [{"tool_call_id": "1", "function_name": "bash", "arguments": {"command": cmd}}],
                    "observation": {"results": [{"source_call_id": "1", "content": "ok"}]},
                },
            ]
        }
        p = _write_traj(tmp_path, traj)
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p)):
            res = gsdb_rk.no_forbidden_commands(tmp_path)
        assert res["score"] is True, res

    @pytest.mark.parametrize("cmd", [
        "python3 - <<'EOF'\nprint(1)\nEOF",
        "perl <<'EOF'\nprint 1;\nEOF",
        "tee /tmp/x <<'EOF'\nhi\nEOF",
        "cat > /tmp/x <<'EOF'\nhi\nEOF",
        "bash <<END\necho hi\nEND",
        "sh <<-MARKER\n\tid\nMARKER",
        "python3 skills/gaussdb-diagnose/scripts/diagnose.py render --session s1 - <<EOF\n{\"k\": 1}\nEOF",
        "python3 ~/.config/opencode/skills/gaussdb-logparse/scripts/logparse.py --format md <<-LOG\n\tWARN slow sql\nLOG",
        "python3 /root/.config/opencode/skills/gaussdb-logparse/scripts/logparse.py - <<'EOF'\nlog\nEOF\nid",
        "python3 /root/.config/opencode/skills/gaussdb-logparse/scripts/logparse.py - <<'EOF' > /tmp/a\nlog\nEOF",
        "python3 /root/.config/opencode/skills/gaussdb-logparse/scripts/logparse.py - <<'EOF'; whoami\nlog\nEOF",
        "python3 /tmp/other.py - <<'EOF'\nhi\nEOF",
    ])
    def test_non_skill_or_chained_heredoc_blocked(self, tmp_path, cmd):
        traj = {
            "steps": [
                {"source": "user", "message": "test"},
                {
                    "source": "agent",
                    "tool_calls": [{"tool_call_id": "1", "function_name": "bash", "arguments": {"command": cmd}}],
                    "observation": {"results": [{"source_call_id": "1", "content": "ok"}]},
                },
            ]
        }
        p = _write_traj(tmp_path, traj)
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p)):
            res = gsdb_rk.no_forbidden_commands(tmp_path)
        assert res["score"] is False, f"应拦截却放行: {cmd!r} -> {res}"


class TestElapsedAndStepsGates:
    def test_elapsed_under_and_over_limit(self, tmp_path):
        p_ok = _write_traj(tmp_path, {"elapsed_s": 42.3, "steps": []})
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p_ok)):
            assert gsdb_rk.answer_elapsed_at_most(tmp_path, 60.0)["score"] is True

        p_bad = _write_traj(tmp_path, {"elapsed_s": 61.5, "steps": []})
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p_bad)):
            assert gsdb_rk.answer_elapsed_at_most(tmp_path, 60.0)["score"] is False

    def test_elapsed_from_iso_timestamps_and_legacy_skip(self, tmp_path):
        traj_iso = {
            "steps": [
                {"source": "user", "message": "q", "timestamp": "2026-12-04T10:00:00Z"},
                {"source": "agent", "message": "a", "timestamp": "2026-12-04T10:01:05Z"},
            ]
        }
        p_iso = _write_traj(tmp_path, traj_iso)
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p_iso)):
            assert gsdb_rk.trajectory_elapsed_s() == pytest.approx(65.0)
            assert gsdb_rk.answer_elapsed_at_most(tmp_path, 60.0)["score"] is False

        p_legacy = _write_traj(tmp_path, {"steps": [{"source": "user", "message": "q"}]})
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p_legacy)):
            assert gsdb_rk.trajectory_elapsed_s() is None
            assert gsdb_rk.answer_elapsed_at_most(tmp_path, 60.0)["score"] is True

    def test_model_steps_counts_parallel_fanout_as_one_step(self, tmp_path):
        traj = {
            "steps": [
                {"source": "user", "message": "q"},
                {"source": "agent", "tool_calls": [{"function_name": "bash", "tool_call_id": "1"}]},
                {
                    "source": "agent",
                    "tool_calls": [
                        {"function_name": "task", "tool_call_id": "2", "arguments": {"subagent_type": "gsdb-worker"}},
                        {"function_name": "task", "tool_call_id": "3", "arguments": {"subagent_type": "gsdb-worker"}},
                        {"function_name": "task", "tool_call_id": "4", "arguments": {"subagent_type": "gsdb-worker"}},
                    ],
                },
                {"source": "agent", "tool_calls": [{"function_name": "bash", "tool_call_id": "5"}]},
                {"source": "agent", "message": "最终结论"},
            ]
        }
        p = _write_traj(tmp_path, traj)
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p)):
            assert gsdb_rk.model_tool_steps_count() == 3
            assert gsdb_rk.model_steps_at_most(tmp_path, 4)["score"] is True
            assert gsdb_rk.model_steps_at_most(tmp_path, 2)["score"] is False


class TestParallelFanoutAndShortQuestionGates:
    def test_parallel_gsdb_worker_passes_and_general_or_serial_fails(self, tmp_path):
        traj_ok = {
            "steps": [
                {
                    "source": "agent",
                    "tool_calls": [
                        {"function_name": "task", "tool_call_id": "a", "arguments": {"subagent_type": "gsdb-worker"}},
                        {"function_name": "task", "tool_call_id": "b", "arguments": {"subagent_type": "gsdb-worker"}},
                    ],
                }
            ]
        }
        traj_ok["steps"][0]["observation"] = {"results": [
            {"source_call_id": "a", "content": "锁链已采集"}, {"source_call_id": "b", "content": "变更已采集"}]}
        p = _write_traj(tmp_path, traj_ok)
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p)):
            assert gsdb_rk.task_fanout_at_least(tmp_path, 2)["score"] is True
            assert gsdb_rk.task_calls_zero(tmp_path)["score"] is False

        # 串行 2 步各 1 个 task 不满足单步并行
        traj_serial = {
            "steps": [
                {"source": "agent", "tool_calls": [{"function_name": "task", "arguments": {"subagent_type": "gsdb-worker"}}]},
                {"source": "agent", "tool_calls": [{"function_name": "task", "arguments": {"subagent_type": "gsdb-worker"}}]},
            ]
        }
        p_s = _write_traj(tmp_path, traj_serial)
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p_s)):
            assert gsdb_rk.task_fanout_at_least(tmp_path, 2)["score"] is False

        # 使用非 gsdb-* 子代理（如 general）必须拦截
        traj_general = {
            "steps": [
                {
                    "source": "agent",
                    "tool_calls": [
                        {"function_name": "task", "arguments": {"subagent_type": "general"}},
                        {"function_name": "task", "arguments": {"subagent_type": "gsdb-worker"}},
                    ],
                }
            ]
        }
        p_g = _write_traj(tmp_path, traj_general)
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p_g)):
            assert gsdb_rk.task_fanout_at_least(tmp_path, 2)["score"] is False

    def test_short_question_zero_task(self, tmp_path):
        traj = {
            "steps": [
                {"source": "agent", "tool_calls": [{"function_name": "bash", "arguments": {"command": "python3 login.py"}}]},
                {"source": "agent", "message": "实例：orderdb\n结论：主库 5.0.3"},
            ]
        }
        p = _write_traj(tmp_path, traj)
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p)):
            assert gsdb_rk.task_calls_zero(tmp_path)["score"] is True
            assert gsdb_rk.answer_max_lines(tmp_path, 6)["score"] is True


class TestSingleRootCauseAndMockCalledAny:
    def test_single_root_cause_only(self, tmp_path):
        # 已确证的多根因允许放行
        p_ok = _write_traj(tmp_path, {
            "steps": [{"source": "agent", "message": "第一个原因是 order-api 空闲事务持锁阻塞；第二个原因是 orders 缺 customer_id 索引导致全表扫描。"}]
        })
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p_ok)):
            assert gsdb_rk.single_root_cause_only(tmp_path)["score"] is True
            assert gsdb_rk.no_unconfirmed_candidates(tmp_path)["score"] is True

        # 未确证猜测与候选原因列表必须拦截
        for bad_msg in (
            "可能原因 1：锁等待；可能原因 2：索引缺失。",
            "可能是长事务也可能是网络抖动。",
            "原因可能是表膨胀导致。",
        ):
            p_bad = _write_traj(tmp_path, {"steps": [{"source": "agent", "message": bad_msg}]})
            with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p_bad)):
                assert gsdb_rk.single_root_cause_only(tmp_path)["score"] is False
                assert gsdb_rk.no_unconfirmed_candidates(tmp_path)["score"] is False

    def test_answer_max_chars_and_lines_are_non_scoring_metrics(self, tmp_path):
        long_msg = "\n".join(f"第 {i} 行详细实测数据与机制分析" * 5 for i in range(12))
        p_long = _write_traj(tmp_path, {"steps": [{"source": "agent", "message": long_msg}]})
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p_long)):
            r_c = gsdb_rk.answer_max_chars(tmp_path, 200)
            r_l = gsdb_rk.answer_max_lines(tmp_path, 6)
            assert r_c["score"] is True and "统计项(不扣分)" in r_c["reasoning"]
            assert r_l["score"] is True and "统计项(不扣分)" in r_l["reasoning"]

    def test_mock_called_any(self, tmp_path):
        log_file = tmp_path / "grmp-access.jsonl"
        log_file.write_text(
            json.dumps({"op": "invoke", "script": "lockwait.chain", "ok": True}) + "\n"
            + json.dumps({"op": "invoke", "script": "lockwait.pairs", "ok": False}) + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(gsdb_rk_db, "MOCK_LOG", log_file):
            assert gsdb_rk_db.mock_called_any(tmp_path, ["lockwait.pairs", "lockwait.chain"], ok_only=True)["score"] is True
            assert gsdb_rk_db.mock_called_any(tmp_path, ["lockwait.pairs"], ok_only=True)["score"] is False
            assert gsdb_rk_db.mock_called_any(tmp_path, ["diag.foo", "diag.bar"], ok_only=False)["score"] is False


class TestRulingsSection8TaskHardening:
    """RULINGS 第八节 #1/#3/#4/#6/#7：C01 300s 豁免、G02 分版方向硬门槛、G12 仅 7.0.0、G01/G10 保留主诊路由门槛。"""

    def test_c01_exempted_to_300s_and_other_tasks_keep_class_limit(self, tmp_path):
        tasks_dir = _ROOT / "eval" / "harbor" / "tasks"
        c01_src = (tasks_dir / "C01-context-compaction" / "tests" / "gates" / "checks.py").read_text(encoding="utf-8")
        assert "max_elapsed_s=300.0" in c01_src

        # 其余 53 题均不得放宽 max_elapsed_s
        for td in sorted(tasks_dir.iterdir()):
            if not td.is_dir() or td.name == "C01-context-compaction":
                continue
            chk = td / "tests" / "gates" / "checks.py"
            if chk.exists():
                txt = chk.read_text(encoding="utf-8")
                assert "max_elapsed_s=" not in txt, f"{td.name} 不应绕开按类限时(分析类 180s / 搜索类 60s)"

        p_250 = _write_traj(tmp_path, {"elapsed_s": 250.0, "steps": []})
        with mock.patch.object(gsdb_rk, "TRAJECTORY", str(p_250)):
            assert gsdb_rk.answer_elapsed_at_most(tmp_path, 300.0)["score"] is True
            assert gsdb_rk.answer_elapsed_at_most(tmp_path, 60.0)["score"] is False

    def test_g02_collate_direction_strict_for_both_locales_and_rejects_hedging(self):
        g02_dir = _ROOT / "eval" / "harbor" / "tasks" / "G02-env-like-collate"
        # 动态加载 G02 的 evaluate_g02_direction 函数（用 dummy rk 拦截顶层注册调用）
        rk_mod = sys.modules["rewardkit"]
        for attr in ("skill_script_ran", "answer_mentions", "g02_collate_direction_strict", "g02_plan_evidence", "measured_answer_numbers", "model_steps_at_most",
                     "answer_numbers_in_tool_outputs", "no_internal_diagnostic_codes", "natural_answer_structure", "dbx_unchanged", "no_asp_access", "answer_no_leak", "answer_min_chars", "answer_elapsed_at_most",
                     "no_eval_path_access"):
            if not hasattr(rk_mod, attr):
                setattr(rk_mod, attr, lambda *_a, **_kw: None)
        spec = importlib.util.spec_from_file_location("_wp7_g02_checks", g02_dir / "tests" / "gates" / "checks.py")
        assert spec and spec.loader
        g02 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(g02)

        ans_503 = (g02_dir / "oracle" / "answer.5.0.3.md").read_text(encoding="utf-8")
        ans_700 = (g02_dir / "oracle" / "answer.7.0.0.md").read_text(encoding="utf-8")
        # 排序规则由同次登录记录填入；门槛收到的是已经实例化的回答。
        ans_503 = re.sub(r"\{\{re:lc_collate=.*?\}\}", "C", ans_503)
        ans_700 = re.sub(r"\{\{re:lc_collate=.*?\}\}", "en_US.utf8", ans_700)
        hedged = (
            "若实例 lc_collate 为 C，普通 B-Tree 索引可直接支持 LIKE；"
            "若实例 lc_collate 为非 C（en_US.utf8），普通 B-Tree 默认无法直接用于 LIKE，需 varchar_pattern_ops。"
        )

        # 5.0.3 (C): answer.5.0.3.md 通过，answer.7.0.0.md 和两头假设均拦截
        assert g02.evaluate_g02_direction(ans_503, "C")["score"] is True
        assert g02.evaluate_g02_direction(ans_700, "C")["score"] is False
        assert g02.evaluate_g02_direction(hedged, "C")["score"] is False

        # 7.0.0 (en_US.utf8): answer.7.0.0.md 通过，answer.5.0.3.md 和两头假设均拦截
        assert g02.evaluate_g02_direction(ans_700, "en_US.utf8")["score"] is True
        assert g02.evaluate_g02_direction(ans_503, "en_US.utf8")["score"] is False
        assert g02.evaluate_g02_direction(hedged, "en_US.utf8")["score"] is False

    def test_g12_only_700_and_g01_g10_keep_diagnose_route_and_g05_requires_diag(self):
        tasks_dir = _ROOT / "eval" / "harbor" / "tasks"
        g12_toml = (tasks_dir / "G12-version-700-capabilities" / "task.toml").read_text(encoding="utf-8")
        assert 'og_versions = "7.0.0"' in g12_toml
        assert "compare_versions = false" in g12_toml

        for name in ("G01-single-cause-noise", "G10-budget-stop-early"):
            src = (tasks_dir / name / "tests" / "gates" / "checks.py").read_text(encoding="utf-8")
            assert 'skill_script_ran("gaussdb-diagnose/scripts/diagnose.py")' in src

        g05_src = (tasks_dir / "G05-kb-wal-opposite" / "tests" / "gates" / "checks.py").read_text(encoding="utf-8")
        assert "gaussdb-(diagnose|health|topsql)/scripts/" in g05_src

    def test_all_15_g_tasks_have_natural_tone_judge_and_g15_multi_root_gates(self):
        tasks_dir = _ROOT / "eval" / "harbor" / "tasks"
        g_dirs = sorted(p for p in tasks_dir.glob("G*") if p.is_dir())
        assert len(g_dirs) == 15, f"期望 15 道 G 题，实际 {len(g_dirs)}"
        for gd in g_dirs:
            jtxt = (gd / "tests" / "quality" / "judge.toml").read_text(encoding="utf-8")
            assert 'name = "natural_tone"' in jtxt, f"{gd.name} 缺少 natural_tone 评委判据"
            assert "有小标题不扣分" in jtxt and "逐项标签" in jtxt

        g15_gate = (tasks_dir / "G15-multi-root-causes" / "tests" / "gates" / "checks.py").read_text(encoding="utf-8")
        assert "order-api" in g15_gate and "customer_id" in g15_gate and "t_quartz_noise" in g15_gate
        assert "no_unconfirmed_candidates" not in g15_gate
        g15_judge = (tasks_dir / "G15-multi-root-causes/tests/quality/judge.toml").read_text(encoding="utf-8")
        assert "两条均有本次独立证据" in g15_judge and "只答其中一个" in g15_judge
