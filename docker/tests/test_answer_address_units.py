"""回答出口的内网地址掩码(docker/opencode-plugins/answer-address.js 与 answer-tone.js 的 maskPrivateAddresses),第二轮复审的几项:

  · 版本号:「数据库版本：GaussDB 10.1.0.100」「build 10.1.0.100」这类(版本词、产品名 + 版本号、build / release)不掩;
  · 前导零:10.01.2.3、192.168.001.1、172.016.0.1 照掩;
  · HTML 注释:只让开巡检状态行「<!-- inspect-status … -->」,别的注释里的地址照掩;
  · 登录地址只认 login.py 自己那一段输出(「# 已登录」到它后面第一张「| 项 | 值 |」表、--status 的会话表),
    同一条命令里接着跑的别的脚本的表格不算;先 cd 到技能目录再跑 scripts/login.py 也认作登录;
  · 出口记下的本会话不掩的地址(keptAddresses)给巡检插件换上的正文用,各会话各算各的。
"""
import json
import pathlib
import shutil
import subprocess

import pytest

_PLUGINS = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins"
_TONE = (_PLUGINS / "answer-tone.js").as_uri()

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")


def _node(tmp_path, source, payload):
    script = tmp_path / "run.mjs"
    script.write_text(source, encoding="utf-8")
    proc = subprocess.run(["node", str(script), _TONE], input=json.dumps(payload), text=True, capture_output=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


_CLEAN = r"""
import fs from "node:fs"
const {cleanAnswer} = await import(process.argv[2])
console.log(JSON.stringify(JSON.parse(fs.readFileSync(0, "utf8")).map(text => {
  const r = cleanAnswer(text)
  return {text: r.text, reverted: Boolean(r.reverted)}
})))
"""


def _pairs(tmp_path, pairs):
    out = _node(tmp_path, _CLEAN, [a for a, _ in pairs])
    assert not any(c["reverted"] for c in out)
    assert [c["text"] for c in out] == [b for _, b in pairs]


def test_product_versions_and_build_numbers_are_not_addresses(tmp_path):
    _pairs(tmp_path, [(text, text) for text in [
        "数据库版本：GaussDB 10.1.0.100，已打过补丁。",
        "当前是 build 10.1.0.100，修复在 Build: 10.2.0.1 里。",
        "release 10.3.0.5 起支持。",
        "GaussDB Kernel 10.1.0.5 与 openGauss 10.1.2.3 都有这个问题。",
        "内核版本为 GaussDB 10.1.0.100。",
    ]])


def test_leading_zero_octets_are_still_private_addresses(tmp_path):
    _pairs(tmp_path, [
        ("客户端 10.01.2.3 与 192.168.001.1 连不上，172.016.0.1 正常，10.1.2.003 也报错。",
         "客户端 x.x.x.3 与 x.x.x.1 连不上，x.x.x.1 正常，x.x.x.003 也报错。"),
        ("rebuild 10.1.2.3 上的索引。", "rebuild x.x.x.3 上的索引。"),             # 单词里的 build 不算版本词
        ("172.15.0.1 与 172.032.0.1 不在私有网段。", "172.15.0.1 与 172.032.0.1 不在私有网段。"),
    ])


def test_html_comments_are_masked_except_the_inspect_status_line(tmp_path):
    status = '<!-- inspect-status {"folder": "巡检/10.31.16.99", "unchecked": ["10.31.16.97 来源"]} -->'
    _pairs(tmp_path, [
        ("结论。\n<!-- 客户端 10.1.2.3 占满连接 -->", "结论。\n<!-- 客户端 x.x.x.3 占满连接 -->"),
        ("<!--\n来源 192.168.3.7\n-->\n结论。", "<!--\n来源 x.x.x.7\n-->\n结论。"),
        ("结论。\n\n" + status + "\n", "结论。\n\n" + status + "\n"),
        ("<!-- E12 来自 10.1.2.3 -->（E12）", "<!-- E12 来自 x.x.x.3 -->"),     # 注释照掩地址,口吻清理仍不动它
    ])


_LOGIN = r"""
import fs from "node:fs"
const {AnswerTone, keptAddresses} = await import(process.argv[2])
const c = JSON.parse(fs.readFileSync(0, "utf8"))
const tone = new AnswerTone(() => {})
c.calls.forEach(([sessionID, command, output], i) => {
  tone.toolStarted({tool: "bash", sessionID, callID: "c" + i}, {command})
  tone.toolFinished({tool: "bash", sessionID, callID: "c" + i}, {output})
})
const kept = id => [...keptAddresses(id)].sort()
console.log(JSON.stringify({main: kept("main"), other: kept("other"), cd: kept("cd"), fake: kept("fake"),
  answer: tone.text({sessionID: "main", messageID: "a1"}, c.answer)}))
"""
SKILL = "/data/config/opencode/skills/gaussdb-login"
LOGIN_API = ("# 已登录\n\n**会话句柄：`h1`**（10.0.0.9 / sales）\n\n本对话的数据库命令带 `--session h1`。\n\n"
             "| 项 | 值 |\n|---|---|\n| 模式 | api（GRMP 中间件） |\n| 实例 IP（dataIp） | 10.0.0.9 |\n\n")
LATER = ("# 体检\n\n| 项 | 值 |\n|---|---|\n| 目标 | 10.7.7.7 |\n\n"                # 同一条命令里接着跑的别的脚本
         "| 句柄 | 应用 | 目标 |\n|---|---|---|\n| h3 | x | 10.5.5.5 |\n")
WRONG_TABLE = "# 已登录\n\n| 别名 | 目标 |\n|---|---|\n| a | 10.6.6.6 |\n"
STATUS = "| 句柄 | 应用 | 目标 | 数据库 | 最后使用 |\n|---|---|---|---|---|\n| h2 | api | 10.0.0.11 | postgres | 12-17 08:00 |\n"


def test_login_addresses_come_only_from_the_login_scripts_own_section(tmp_path):
    calls = [
        ["main", "python3 %s/scripts/login.py --alias db-primary && python3 /x/gaussdb-health/scripts/health.py" % SKILL,
         LOGIN_API + LATER],
        ["main", "python3 %s/scripts/login.py --alias db-x" % SKILL, WRONG_TABLE],
        ["cd", "cd %s && python3 scripts/login.py --alias db-primary" % SKILL, LOGIN_API],
        ["cd", "cd %s/scripts && python3 login.py --status" % SKILL, STATUS],
        ["fake", "cat %s/SKILL.md; python3 /tmp/login.py" % SKILL, LOGIN_API],
        ["fake", "python3 scripts/login.py --alias db-primary", LOGIN_API],
    ]
    got = _node(tmp_path, _LOGIN, {"calls": calls,
                                   "answer": "主库 10.0.0.9；体检目标 10.7.7.7；会话表 10.5.5.5；别名 10.6.6.6。"})
    assert got["main"] == ["10.0.0.9"], "别的脚本的「| 目标 |」行、不是「| 项 | 值 |」的表都不算"
    assert got["cd"] == ["10.0.0.11", "10.0.0.9"], "先 cd 到技能目录再跑 scripts/login.py 也是登录"
    assert got["fake"] == [] and got["other"] == [], "不是 gaussdb-login 的命令、别的会话都不算"
    assert got["answer"] == "主库 10.0.0.9；体检目标 x.x.x.7；会话表 x.x.x.5；别名 x.x.x.6。"
