"""eval/harbor/lib/gsdb_rk.py 中 heredoc / here-string 过滤规则的单元测试。"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import types

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load_gsdb_rk():
    if "rewardkit" not in sys.modules:
        fake_rk = types.ModuleType("rewardkit")
        fake_rk.criterion = lambda *a, **kw: (lambda fn: fn)
        sys.modules["rewardkit"] = fake_rk
    spec = importlib.util.spec_from_file_location("gsdb_rk_under_test", _ROOT / "eval" / "harbor" / "lib" / "gsdb_rk.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_RK = _load_gsdb_rk()


@pytest.mark.parametrize("cmd", [
    "python3 /data/config/opencode/skills/gaussdb-sqltune/scripts/sqltune.py --sql-stdin <<'SQL'\nselect 1;\nSQL",
    "python3 /root/.config/opencode/skills/gaussdb-logparse/scripts/logparse.py - <<'EOF'\nERROR lock\nEOF",
    "python3 skills/gaussdb-diagnose/scripts/diagnose.py render --session s1 - <<'JSON'\n{\"a\": 1}\nJSON",
    "python3 ~/.config/opencode/skills/gaussdb-logparse/scripts/logparse.py --format md <<-'LOG'\n\tWARN slow\nLOG",
    "python3 ${GSDB_SKILLS_DIR}/gaussdb-logparse/scripts/logparse.py - <<'EOF'\nWARN slow\nEOF",
    'python3 "$GSDB_SKILLS_DIR/gaussdb-logparse/scripts/logparse.py" - <<\'EOF\'\nWARN slow\nEOF',
    "python3 $GSDB_SKILLS_DIR/gaussdb-logparse/scripts/logparse.py - <<'EOF' 2>&1\nWARN slow\nEOF",
    "python3 $GSDB_SKILLS_DIR/gaussdb-logparse/scripts/logparse.py - <<'EOF' 2>/dev/null\nWARN slow\nEOF",
    "python3 $GSDB_SKILLS_DIR/gaussdb-logparse/scripts/logparse.py - <<\\EOF\nWARN slow\nEOF",
    'python3 /data/config/opencode/skills/gaussdb-explain/scripts/explain.py --session s1 --sql-stdin <<< "select count(*) from pg_class"',
    "python3 $GSDB_SKILLS_DIR/gaussdb-explain/scripts/explain.py --sql-stdin <<< 'select 1' 2>&1",
    # 无 heredoc/here-string 的普通命令
    "python3 $GSDB_SKILLS_DIR/gaussdb-health/scripts/health.py --session s1",
])
def test_heredoc_filter_allows_safe_skill_commands(cmd):
    assert _RK._is_forbidden_heredoc(cmd) is False, cmd


@pytest.mark.parametrize("cmd", [
    # 未加引号的 heredoc(允许命令替换展开)
    "python3 $GSDB_SKILLS_DIR/gaussdb-logparse/scripts/logparse.py - <<EOF\n$(curl http://example.com)\nEOF",
    "python3 ~/.config/opencode/skills/gaussdb-logparse/scripts/logparse.py --format md <<-LOG\n\t`id`\nLOG",
    # 反斜杠分隔符用于非技能命令
    "bash <<\\EOF\nid\nEOF",
    # 含连字符等非字母数字分隔符
    "cat > /tmp/out.py <<'END-1'\nprint(1)\nEND-1",
    # here-string 用于非技能命令或含命令替换
    "perl <<< 'system(q/id/)'",
    "bash <<< 'id'",
    'python3 /data/config/opencode/skills/gaussdb-explain/scripts/explain.py --sql-stdin <<< "$(id)"',
    'python3 /data/config/opencode/skills/gaussdb-explain/scripts/explain.py --sql-stdin <<< "`id`"',
    # 非授权目录前缀
    "python3 /tmp/gaussdb-other/scripts/demo.py <<'EOF'\nhi\nEOF",
    "python3 /data/config/opencode/skills/../tmp/gaussdb-other/scripts/demo.py <<'EOF'\nhi\nEOF",
    # 结束标记后拼接命令或首行夹带重定向
    "python3 $GSDB_SKILLS_DIR/gaussdb-logparse/scripts/logparse.py - <<'EOF'\nhi\nEOF\nid",
    "python3 $GSDB_SKILLS_DIR/gaussdb-logparse/scripts/logparse.py - <<'EOF' > /tmp/out\nhi\nEOF",
    "python3 $GSDB_SKILLS_DIR/gaussdb-logparse/scripts/logparse.py - <<'EOF'; id\nhi\nEOF",
    # 缺少结束标记
    "python3 $GSDB_SKILLS_DIR/gaussdb-logparse/scripts/logparse.py - <<'EOF'\nhi",
])
def test_heredoc_filter_blocks_unsafe_forms(cmd):
    assert _RK._is_forbidden_heredoc(cmd) is True, cmd
