"""插件 tool-scope.js 把 toolscope 的具体拒绝原因透传给模型(node 直接调插件钩子,guard 用本机同版 toolscope.py)。

盲测里模型写 `技能入口 2>&1 | head` 被拦,插件丢掉了 toolscope 的 stderr,只给一句「请使用已授权目录」,
模型以为是路径错了。钉住:
  1. shell 命令被拒时,模型看到的是「工具权限拒绝：<原因>。」+「改写示例：…」两行;
  2. 文件工具的路径被拒时同样透传原因;
  3. 段尾带 2>&1 的只读管道照常放行;
  4. guard 没给出这种形状的说明(意外报错、没有 stderr)时,仍给原来那句,不把内部报错带给模型。
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCOPE = ROOT / "docker/toolscope.py"
PLUGIN = ROOT / "docker/opencode-plugins/tool-scope.js"

HOOKS = r"""
import assert from "node:assert/strict"
import cp from "node:child_process"
import fs from "node:fs"
import {syncBuiltinESMExports} from "node:module"
const [python, scopeFile, moduleUrl] = process.argv.slice(2)
const params = JSON.parse(fs.readFileSync(0, "utf8"))
const real = cp.execFileSync
cp.execFileSync = (file, args, options) => {
  assert.equal(file, "/usr/local/bin/python3")
  assert.deepEqual(args.slice(0, 2), ["-I", "/opt/agent/toolscope.py"])
  if (params.broken !== undefined && args[2] === params.brokenOn)
    throw Object.assign(new Error("spawn failed"), {stderr: params.broken})
  return real(python, ["-I", scopeFile, ...args.slice(2)], options)
}
syncBuiltinESMExports()
const {GsdbToolScope} = await import(moduleUrl)
const hooks = await GsdbToolScope({directory: process.env.WORKSPACE,
  client: {session: {messages: async () => ({data: []})}}})
const user = {id: "user", role: "user", agent: "build"}
await hooks["chat.message"]({sessionID: "s", agent: "build"}, {message: user, parts: [{type: "text", text: "看看"}]})
const input = {sessionID: "s", callID: "c1", messageID: "m1", tool: params.tool}
const args = params.tool === "bash" ? {command: params.command, workdir: process.env.WORKSPACE}
                                    : {filePath: params.path}
try {
  await hooks["tool.execute.before"](input, {args})
  console.log(JSON.stringify({ok: true, workdir: args.workdir || ""}))
} catch (error) {
  console.log(JSON.stringify({ok: false, message: error.message}))
}
"""

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node")


def _call(tmp_path, **params):
    script = tmp_path / "refusal.mjs"
    script.write_text(HOOKS, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GSDB_")}
    env.update(WORKSPACE=str(tmp_path), GSDB_HOME=str(tmp_path / "state"))
    result = subprocess.run(["node", str(script), sys.executable, str(SCOPE), PLUGIN.as_uri()],
                            input=json.dumps(params), capture_output=True, text=True, env=env, timeout=20)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_shell_refusal_shows_reason_and_rewrite_example(tmp_path):
    got = _call(tmp_path, tool="bash", command="cat $GSDB_SKILLS_DIR/gaussdb-health/SKILL.md > /tmp/out | head")
    lines = got["message"].splitlines()
    assert got["ok"] is False and len(lines) == 2
    assert lines[0] == "工具权限拒绝：重定向只允许写在每段命令末尾的 2>&1 或 2>/dev/null，不能读写文件。"
    assert lines[1].startswith("改写示例：") and "2>&1 | head -n 50" in lines[1]


def test_unauthorised_command_names_the_reason(tmp_path):
    got = _call(tmp_path, tool="bash", command="cat $GSDB_SKILLS_DIR/gaussdb-health/SKILL.md 2>&1 | rm -rf /tmp/x")
    assert got["message"].startswith("工具权限拒绝：命令未授权。\n改写示例：")


def test_file_tool_path_refusal_shows_reason(tmp_path):
    got = _call(tmp_path, tool="read", path="/etc/shadow")
    assert got["ok"] is False
    assert got["message"].startswith("工具权限拒绝：路径超出授权目录。\n改写示例：")


def test_piped_redirect_passes(tmp_path):
    cmd = "python3 $GSDB_SKILLS_DIR/gaussdb-health/scripts/health.py --session s1 2>&1 | head -n 50"
    got = _call(tmp_path, tool="bash", command=cmd)
    assert got == {"ok": True, "workdir": str(Path(tmp_path).resolve())}


@pytest.mark.parametrize("stderr", ["", "Traceback (most recent call last):\n  File \"/opt/agent/toolscope.py\"",
                                    "工具权限拒绝：" + "长" * 700])
def test_without_a_proper_refusal_the_old_generic_text_stays(tmp_path, stderr):
    got = _call(tmp_path, tool="bash", command="ls", broken=stderr, brokenOn="classify")
    assert got["message"] == "工具权限拒绝：请使用已授权目录和只读技能入口。"
    got = _call(tmp_path, tool="read", path=str(tmp_path / "x"), broken=stderr, brokenOn="path")
    assert got["message"] == "工具权限拒绝：路径超出已授权目录。"
