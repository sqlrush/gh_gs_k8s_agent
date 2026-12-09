"""评测痕迹扫描(delivery/replay_refs.py):回放题号、轨迹名、旧 Harbor 题号与回放场景对象名,
不误中知识库编号与通用例子;范围按交付清单取,未登记的 common 文件单列。"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))   # 根 pytest.ini 用 importlib 模式
from delivery_testlib import _load  # noqa: E402

refs = _load("replay_refs")


def test_marks_catch_question_ids_and_trajectory_names_but_not_kb_case_ids():
    hits = refs.MARKS.findall("回放 SQL-3、CPU-3 与 IO-1;轨迹 h-CHG-1-v161ws3-k1;1.6.1 回放评测")
    assert {"SQL-3", "CPU-3", "IO-1", "h-CHG-1", "v161ws3", "回放评测"} <= set(hits)
    assert not refs.MARKS.findall("案例 GS-CHG-003、SQL-92 标准之外的 CHG-1a、x-CPU-3")


def test_scenario_names_come_from_world_files(tmp_path):
    (tmp_path / "A-1").mkdir()
    (tmp_path / "A-1" / "world.yaml").write_text(
        "tables:\n  - acct.t_acct_txn\n  - trade.t_order\nsessions:\n  - app: batch-svc\n    user: batch_user\n"
        "    db: coredb\n  - db: postgres\nmix:\n  app: {trade-svc: 0.8, order-svc: 0.2}\n", encoding="utf-8")
    names = refs.scenario_names(tmp_path)
    assert {"acct.t_acct_txn", "t_acct_txn", "trade.t_order", "batch-svc", "batch_user", "coredb",
            "trade-svc", "order-svc"} <= names
    assert "t_order" not in names and "postgres" not in names


def test_scan_reports_file_line_and_what_matched(tmp_path):
    src = tmp_path / "agent" / "x.py"
    src.parent.mkdir()
    src.write_text("# 读冷数据的大报表\n# 回放 SQL-3 里 acct.t_acct_txn 慢\n# FROM t_order 只是例子\n", encoding="utf-8")
    hits = refs.scan([src], {"acct.t_acct_txn", "t_acct_txn"}, tmp_path)
    assert hits == [("agent/x.py", 2, "SQL-3、acct.t_acct_txn")]


def test_scope_skips_tests_and_testdata():
    files = refs.scope_files()
    assert files and not any({"tests", "testdata"} & set(p.relative_to(refs.ROOT).parts) for p in files)
    assert any(p.name == "tool-scope.js" for p in files) and any(p.name == "AGENTS.md" for p in files)
    rels = {p.relative_to(refs.ROOT).as_posix() for p in files}
    assert {"agent/AGENTS-kb-import.md", "docker/modelbroker.py", "docker/podctl.py"} <= rels
    assert any(r.startswith("agent/scripts/registry/") for r in rels)


def test_marks_catch_old_harbor_ids_but_not_lookalikes():
    line = ("(2026-12-01 v1.5.6,Harbor E04)、Harbor 试跑 A01、Harbor 试跑缺陷 A、试跑缺陷 B、Harbor A15a;"
            "# A12:Top SQL;回放题目录 H-CHG-1;Harbor 的子进程")
    hits = refs.MARKS.findall(line)
    assert {"Harbor E04", "Harbor 试跑 A01", "Harbor 试跑缺陷 A", "试跑缺陷 B", "Harbor A15a", "A12", "H-CHG-1",
            "Harbor"} <= set(hits)
    assert not refs.MARKS.findall("案例 GS-A12-003、0xA12、x.A12、A12b3、E041、harbor_job、--harbor-job、UTF-8、H01、Z12")


def test_marks_and_names_are_found_right_next_to_chinese_text():
    assert refs.MARKS.findall("按CHG-1的轨迹h-LCK-3-v161ws3-k1看,A12题里") == ["CHG-1", "h-LCK-3", "v161ws3", "A12"]
    names = refs.name_pattern({"acct.t_acct_txn"})
    assert names.findall("表acct.t_acct_txn慢") == ["acct.t_acct_txn"]


_MANIFEST = '''FORMAT = 1
SOURCE_ROOT = "agent"
SKILL_EXCLUDE_DIRS = ("testdata", "tests", "__pycache__")
PACKAGES = {"diag": {"skills": ("s1",), "agents_md": "AGENTS.md", "whitelist": False, "extra": ()}}
COMMON = {"shared": ("a.py", "pkg/*"), "diag": ()}
'''


def _fake_repo(root):
    files = {
        "delivery/manifest.py": _MANIFEST,
        "docker/Dockerfile": "COPY docker/x.py docker/entrypoint.sh /usr/local/bin/\n",
        "docker/x.py": "# Harbor 的子进程运行在 Mac\n",
        "docker/not_in_image.py": "# Harbor E04\n",
        "docker/opencode-plugins/p.js": "// 回放 LCK-3\n",
        "agent/AGENTS.md": "按机制写\n",
        "agent/common/a.py": "# 2026-12-01 Harbor 试跑缺陷 A\n",
        "agent/common/pkg/m.py": "# 干净\n",
        "agent/common/b.py": "# 起因(PRC-1 回放)\n",
        "agent/common/tests/t.py": "# CHG-1\n",
        "agent/scripts/registry/health/r.yaml": "# 回放题 REP-3\n",
        "agent/skills/s1/SKILL.md": "# s1\n",
        "agent/skills/s1/scripts/s.py": "# Harbor A12\n",
        "agent/skills/s1/tests/t.py": "# Harbor A12\n",
        "agent/skills/s2/SKILL.md": "# 不在清单里 Harbor B02\n",
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")


def test_scope_follows_the_manifest_and_lists_unregistered_common_files_apart(tmp_path, capsys):
    _fake_repo(tmp_path)
    files, unreg = refs.scope(tmp_path)
    rels = {p.relative_to(tmp_path).as_posix() for p in files}
    assert rels == {"agent/AGENTS.md", "agent/common/a.py", "agent/common/pkg/m.py", "agent/skills/s1/SKILL.md",
                    "agent/skills/s1/scripts/s.py", "agent/scripts/registry/health/r.yaml", "docker/x.py",
                    "docker/opencode-plugins/p.js"}
    assert [p.relative_to(tmp_path).as_posix() for p in unreg] == ["agent/common/b.py"]
    assert refs.main([str(tmp_path)]) == 1
    out = capsys.readouterr().out
    for line in ("agent/common/a.py:1: Harbor 试跑缺陷 A", "agent/skills/s1/scripts/s.py:1: Harbor A12",
                 "docker/x.py:1: Harbor", "docker/opencode-plugins/p.js:1: LCK-3",
                 "agent/scripts/registry/health/r.yaml:1: REP-3", "[未登记] agent/common/b.py:1: PRC-1"):
        assert line in out
    assert "not_in_image" not in out and "s2/" not in out and "tests/" not in out
