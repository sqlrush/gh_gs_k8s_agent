"""答完后的压缩不再自动续跑(2026-12-03,v1.5.9)。

opencode 1.18.27 每一步结束都判一次上下文是否过了压缩阈值(最终回答那一步也判),压缩完默认插一条合成的
「Continue if you have next steps…」再跑一轮;模型已经答完时多跑工具或用 question 工具提问(冒烟被判「在等人回答」)。
没有配置开关(compaction.auto=false 会连压缩一起关掉),用镜像里的本地插件钩子 experimental.compaction.autocontinue
只在「压缩前最后一条是已答完的助手消息」时不续跑。真 opencode 的行为由 scripts/check-opencode-autocontinue.py 核对。
"""
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))

import podctl  # noqa: E402

_ENV = {"MODEL_PROXY_URL": "http://127.0.0.1:4099/model", "MODEL_ID": "m"}
_PLUGIN_DIR = "/opt/agent/opencode-plugins/"
_SRC = _ROOT / "docker" / "opencode-plugins" / "no-autocontinue.js"


@pytest.mark.parametrize("role", ["runtime", "kb-import"])
def test_every_rendered_config_loads_the_plugin_from_the_image(role):
    """三条启动路径(K8s 槽位 slotrun、按需模式与鲲鹏沙箱的 entrypoint.sh)都经 podctl 渲染 opencode.json。"""
    cfg = podctl.render_opencode_config(dict(_ENV, AGENT_ROLE=role))
    assert cfg["plugin"] == list(podctl.OPENCODE_PLUGINS) == ["file://" + _PLUGIN_DIR + _SRC.name]


def test_the_plugin_is_an_image_file_owned_by_root_not_the_writable_config_dir():
    """插件按绝对路径从 /opt/agent 加载:那里归 root、只读;配置目录对槽位用户可写,不用它的 plugin/ 自动发现。"""
    lines = [ln.strip() for ln in (_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8").splitlines()]
    base_end = next(i for i, ln in enumerate(lines) if ln.startswith("FROM ") and i > 0 and " AS base" not in ln)
    copy = [i for i, ln in enumerate(lines[:base_end]) if ln.startswith("COPY docker/opencode-plugins/ " + _PLUGIN_DIR)]
    chown = [i for i, ln in enumerate(lines[:base_end]) if "chown -R root:root /opt/agent" in ln and "go-w" in ln]
    assert len(copy) == 1 and chown and copy[0] < chown[0], "COPY 要在 base 阶段、统一归 root 的那条 RUN 之前"
    assert _SRC.is_file()
    for spec in podctl.OPENCODE_PLUGINS:
        assert spec.startswith("file://" + _PLUGIN_DIR) and (_ROOT / "docker" / "opencode-plugins" / spec.rsplit("/", 1)[1]).is_file()


def test_the_plugin_only_stops_the_continue_after_a_finished_answer():
    src = _SRC.read_text(encoding="utf-8")
    code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("//"))
    assert '"experimental.compaction.autocontinue"' in code
    assert "if (input.overflow) return" in code, "模型服务报超长后的重放不管"
    assert re.search(r'NOT_DONE\s*=\s*\["tool-calls",\s*"unknown"\]', code), "回答到一半(上一步是工具调用)照常续跑"
    assert 'prev.role === "assistant"' in code and "!prev.error" in code
    assert "if (done) output.enabled = false" in code and code.count("output.enabled") == 1, "只在答完时关,别的情况不碰"


def test_the_plugin_has_no_dependencies_and_exports_a_single_plugin():
    """镜像里 npm 离线:不能 import 任何包。opencode 把模块的每个导出都当插件加载,只能导出插件函数本身。"""
    code = "\n".join(ln for ln in _SRC.read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("//"))
    assert not re.search(r"^\s*import\s|\brequire\(|\bimport\(", code, re.M)
    assert len(re.findall(r"^export\s", code, re.M)) == 1


def test_the_plugin_leaves_searchable_marks_in_the_opencode_log():
    """现场从 opencode.log 判断插件是否生效:loaded / skip / keep / error 都带 gsdb-no-autocontinue。"""
    src = _SRC.read_text(encoding="utf-8")
    assert 'const SERVICE = "gsdb-no-autocontinue"' in src and "client.app.log" in src
    # opencode 1.18.27 的文件日志不记 service 字段(实测),标记要放进正文
    assert "const line = `${SERVICE} ${message}`" in src and "message: line" in src
    for mark in ('"loaded"', '"skip: ', '"keep: ', '"error: '):
        assert mark in src, mark
    assert re.search(r"catch \(e\) \{\s*await log\(client, \"error\"", src), "出错要留一行再按默认续跑"
