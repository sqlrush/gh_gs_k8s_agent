"""agent/tools/wording_scan.py:交付范围内的禁用称呼 / 内部实例代号 / 内部路径扫描。

规则要拦得住「行方 / 贵方 / 贵行 / 称呼用的客户 / og5」,又不能误报「执行方式」「客户端」「log5」这类词;
扫描范围要和交付包一致(按 delivery/manifest.py 选,另加进镜像的 docker/ 文件与修改说明)。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from tools import wording_scan as ws  # noqa: E402


def _rules(text: str):
    return [(h.rule, h.word) for h in ws.scan_text("x.md", text)]


@pytest.mark.parametrize("text,expect", [
    ("目录不存在 = 行方尚未导入", [("称呼", "行方")]),
    ("导入前请确认与贵方规范的对齐", [("称呼", "贵方")]),
    ("请贵行运维开启", [("称呼", "贵行")]),
    ("交给客户确认", [("称呼", "客户")]),
    ("用户点名了实例别名（如「og5」）", [("内部实例代号", "og5")]),
    ("openGauss 5.0.3 / og7 7.0.0 实测", [("内部实例代号", "og7")]),
    ("cd ~/gh_agent_k8s-161/agent", [("内部路径", "gh_agent_k8s")]),
    ("见 docs/test/2026-08-03-x.md", [("内部路径", "docs/test/")]),
])
def test_rules_catch_the_banned_words(text, expect):
    assert _rules(text) == expect


@pytest.mark.parametrize("text", [
    "改写这条语句的执行方式", "给到可执行方向", "客户端 TCP 端口", "本行白名单", "行内规范", "部署方白名单", "log5 og5x",
    "openGauss 5.0.3 实测", "--alias db01",
])
def test_rules_leave_ordinary_words_alone(text):
    assert _rules(text) == []


def test_deploy_party_is_only_a_hint_and_test_repo_is_kept():
    assert [(h.rule, h.word) for h in ws.scan_text("x.md", "部署方白名单;部署方式不变", ws.HINTS)] == [("提示", "部署方")]
    assert list(ws.scan_text("delivery/manifest.py", 'TEST_REPO = "gh_agent_k8s"  # 测试仓库')) == []


def test_scope_covers_the_whole_registry_shipped_in_the_image():
    """install-opencode.sh 把 agent/scripts/registry/ 整目录装进镜像:没有技能引用的定义(db_info、by_user、top_by)也要扫。"""
    root = ws.ROOT.resolve()
    rels = {p.relative_to(root).as_posix() for p in ws.scope()}
    registry = {p.relative_to(root).as_posix() for p in (root / "agent/scripts/registry").rglob("*")
                if p.is_file() and "__pycache__" not in p.parts}
    assert registry and registry <= rels
    assert {"agent/scripts/registry/health/db_info.yaml", "agent/scripts/registry/session/by_user.yaml",
            "agent/scripts/registry/session/top_by.yaml"} <= rels


def test_local_mock_alias_is_kept_only_on_its_registered_lines():
    rel = "k8s/local/configmap-agent-local.yaml"
    text = ("  # 本地 mock 的 dataIp 映射:10.0.0.9→og5、10.0.0.12→og-std\n"
            "    og5=10.0.0.9/postgres          # 测试库\n")
    assert list(ws.scan_text(rel, text)) == []
    assert [(h.rule, h.word) for h in ws.scan_text(rel, "    og5=10.0.0.10/x\n")] == [("内部实例代号", "og5")]
    assert [(h.rule, h.word) for h in ws.scan_text("k8s/base/x.yaml", text)] == [("内部实例代号", "og5")] * 2


def test_hit_carries_the_line_number_and_context():
    (hit,) = list(ws.scan_text("a/b.md", "第一行\n第二行 行方 说明\n"))
    assert (hit.path, hit.line, hit.context) == ("a/b.md", 2, "第二行 行方 说明")


def test_scope_follows_the_delivery_manifest():
    rels = {p.relative_to(ws.ROOT.resolve()).as_posix() for p in ws.scope()}
    assert {"agent/AGENTS.md", "agent/AGENTS-kb-import.md", "agent/common/notentry.py",
            "agent/skills/gaussdb-kb-import/references/kb-contract.md", "docker/entrypoint.sh",
            "docker/search_docs.py", "delivery/manifest.py"} <= rels
    assert any(r.startswith("docs/delivery/") and r.endswith("修改说明.md") for r in rels)
    assert not any("/tests/" in r or "/testdata/" in r or "__pycache__" in r for r in rels)
    assert "agent/tools/wording_scan.py" not in rels          # 工具本身不进交付,规则里的词不算命中
    assert {"k8s/release/changes.yaml", "docs/版本说明.md", "docs/对接清单-各方要做什么.md"} <= rels   # 离线包
    assert not any(r.startswith(("docs/specs/", "docs/plans/")) for r in rels), "离线包排除的内部文档不扫"
    deltas = sorted(r for r in rels if r.startswith("docs/delivery/scripts-delta-"))
    assert len(deltas) == 1, "历次已交付的增量不扫,只扫本版新增的那一份:%s" % deltas


@pytest.mark.parametrize("before,after", [
    ("目录不存在 = 行方尚未导入;授不授由贵方决定", "目录不存在 = 本行尚未导入;授不授由本行决定"),
    ("用户点名了实例别名（如「og5」）;kb.py overview [--alias og5]", "用户点名了实例别名（如「db01」）;kb.py overview [--alias db01]"),
    ("# og5 实测;og5(openGauss 5.0.3)与 og7(7.0.0);og5 5.0.3 / og7 7.0.0",
     "# openGauss 5.0.3 实测;openGauss 5.0.3与 openGauss 7.0.0;openGauss 5.0.3 / openGauss 7.0.0"),
    ("改写这条语句的执行方式;客户端;本行规范", "改写这条语句的执行方式;客户端;本行规范"),
])
def test_fix_rewrites_to_the_agreed_wording(before, after):
    assert ws.fixed(before) == after
    assert not [h for h in ws.scan_text("x.md", ws.fixed(before)) if h.rule != "内部路径"]
