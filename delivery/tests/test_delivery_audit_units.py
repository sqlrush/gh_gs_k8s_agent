"""交付清单复核脚本(delivery/worktree_audit.py):git 状态解析、新增 / 删除文件的去向与漏登记、残留登记。"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))   # 根 pytest.ini 用 importlib 模式
from delivery_testlib import MANIFEST, ROOT, _load, assemble  # noqa: E402

audit_mod = _load("worktree_audit")


def test_status_parsing_counts_renames_as_add_plus_delete_and_ignores_staged_then_removed():
    raw = "?? agent/common/x.py\0 D agent/common/gone.py\0R  agent/new.py\0agent/old.py\0A  docs/a.md\0" \
          "AM agent/b.py\0AD agent/tmp.py\0 M agent/kept.py\0"
    added, deleted = audit_mod.parse_status(raw)
    assert added == ["agent/common/x.py", "agent/new.py", "docs/a.md", "agent/b.py"]
    assert deleted == ["agent/common/gone.py", "agent/old.py"]


def test_diff_parsing_against_a_tag():
    raw = "A\0agent/x.py\0D\0agent/y.py\0R087\0agent/o.py\0agent/n.py\0M\0agent/m.py\0"
    assert audit_mod.parse_diff(raw) == (["agent/x.py", "agent/n.py"], ["agent/y.py", "agent/o.py"])


def test_audit_reports_destinations_unregistered_and_stale_entries():
    shipped = audit_mod.shipped_map(assemble, MANIFEST, ROOT)
    added = ["agent/common/notentry.py", "agent/common/zz_unregistered.py",
             "agent/skills/gaussdb-sqltune/scripts/sqltune.py", "agent/skills/gaussdb-sqltune/tests/t.py",
             "eval/harbor/x.yaml", "docker/opencode-plugins/x.js"]
    deleted = ["agent/common/sql.py", "agent/common/answer_templates/old.md", "agent/tests/test_x.py"]
    rows, errors = audit_mod.audit(MANIFEST, ROOT, added, deleted, shipped)
    where = {path: dest for _, path, dest in rows}
    assert "diag:common/notentry.py" in where["agent/common/notentry.py"]
    assert "kbimport:common/notentry.py" in where["agent/common/notentry.py"]
    assert where["agent/skills/gaussdb-sqltune/scripts/sqltune.py"].startswith("进包 diag:skills/gaussdb-sqltune/")
    assert where["agent/skills/gaussdb-sqltune/tests/t.py"].startswith("不交付")
    assert where["eval/harbor/x.yaml"] == where["docker/opencode-plugins/x.js"] == "不在交付范围"
    assert len(errors) == 2
    assert "common/zz_unregistered.py 的归属是 空" in errors[0]
    assert "common/sql.py 已删除" in errors[1], "目录通配登记(answer_templates/*)的文件删掉不算残留"
    text = audit_mod.report(rows, errors)
    assert "eval/harbor/ 1 个" in text and "docker/opencode-plugins/ 1 个" in text and text.count("错误:") == 2


def test_audit_without_assembly_still_tells_registered_from_unregistered_common_files():
    rows, errors = audit_mod.audit(MANIFEST, ROOT, ["agent/common/notentry.py", "agent/common/zz.py"], [], {})
    where = {path: dest for _, path, dest in rows}
    assert where["agent/common/notentry.py"].startswith("登记为 shared")
    assert len(errors) == 1 and "common/zz.py" in errors[0]
    assert audit_mod.report([], []).startswith("清单核对通过")


def test_untracked_files_that_reach_a_package_or_the_runtime_image_must_be_committed():
    """转化脚本按标签 git archive、正式镜像按标签构建:漏提交的文件两边都不会带上(插件缺文件时 opencode 静默不加载)。"""
    untracked = ["docker/opencode-plugins/new-helper.js", "agent/common/zz.py", "agent/tests/test_zz.py",
                 "agent/grmp_middleware/fixtures/x.json", "agent/grmp_middleware/grmp_mock/replay/world.py",
                 "agent/skills/gaussdb-sqltune/.ruff_cache/x", "agent/tools/new_tool.py", "agent/scripts/kb-e2e.md",
                 "eval/harbor/x.yaml", "docker/tests/test_x.py",
                 "agent/skills/gaussdb-sqltune/scripts/__pycache__/x.cpython-312.pyc", "docs/delivery/scripts-x.sql"]
    pending = audit_mod.must_commit(untracked, {"docs/delivery/scripts-x.sql": ["diag:whitelist/scripts-x.sql"]})
    assert pending == ["agent/common/zz.py", "docker/opencode-plugins/new-helper.js", "docs/delivery/scripts-x.sql"]
    text = audit_mod.report([], [], pending)
    assert "未提交(会进交付包或 runtime 镜像,打标签前必须提交):agent/common/ 1 个" in text
    assert "docker/opencode-plugins/ 1 个" in text and "清单核对通过" in text



def test_image_ignored_matches_dockerignore():
    """审计口径与 .dockerignore 一致:agent/ 下排除的目录、任意层排除的缓存目录(**/x,不含通配的那几条)。"""
    lines = [line.strip() for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()]
    entries = [line for line in lines if line and not line.startswith("#")]
    assert {e.rstrip("/") for e in entries if e.startswith("agent/")} == {p.rstrip("/") for p in audit_mod.IMAGE_IGNORED}
    assert {e[3:] for e in entries if e.startswith("**/") and "*" not in e[3:]} == set(audit_mod.CACHE_DIRS)
