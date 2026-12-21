"""回答出口的插件一侧(v1.7.1,docker/opencode-plugins/wl-exit.js):只在可能命中时起 Python,命中换成清理后的正文。

  · 普通回答(没有申请标题、不像 SQL)不起进程,原样返回;
  · 复述白名单正文、编号没登记的申请区块:换成 common/evidence/wl_answer.py 清理后的正文;
  · 检查跑不成(脚本出错、输出不是 JSON)原样放行;台账路径不合格的不传;
  · tool-scope.js 在 experimental.text.complete 里接上它(本轮有首诊台账时按台账核对)。
"""
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_PLUGINS = _AGENT.parent / "docker" / "opencode-plugins"
_CHECK = _AGENT / "common" / "evidence" / "wl_answer.py"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

SOURCE = r"""
const {wlExitText, wlSuspect} = await import(process.argv[2])
const input = JSON.parse(process.argv[3])
const calls = []
const run = input.fake ? (cmd, args, opts) => { calls.push([cmd, args]); return input.fake } : undefined
const out = wlExitText(input.text, input.ledger, {python: process.argv[4], script: process.argv[5], append: Boolean(input.append), ...(run ? {run} : {})})
console.log(JSON.stringify({out, suspect: wlSuspect(input.text), calls}))
"""


def _node(tmp_path, text, ledger=None, fake=None, script=_CHECK, append=False):
    payload = json.dumps({"text": text, "ledger": ledger, "fake": fake, "append": append})
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin", "GSDB_HOME": str(tmp_path)}
    proc = subprocess.run(["node", "--input-type=module", "-", (_PLUGINS / "wl-exit.js").as_uri(), payload,
                           sys.executable, str(script)], input=SOURCE, text=True, capture_output=True, env=env,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_plain_answers_do_not_start_a_process(tmp_path):
    got = _node(tmp_path, "当前有 12 个活跃会话，主要在等锁。", fake='{"ok": false, "text": "不该被用到"}')
    assert got == {"out": "当前有 12 个活跃会话，主要在等锁。", "suspect": False, "calls": []}


def test_an_unregistered_proposal_block_is_removed_by_the_real_check(tmp_path):
    text = "结论：还不能确定。\n\n### 建议加入白名单的 SQL（申请编号 P-20261216-3f9a2c）\n\n```sql\nSELECT 1 FROM pg_stat_database_conflicts\n```\n"
    got = _node(tmp_path, text)
    assert got["suspect"] and "pg_stat_database_conflicts" not in got["out"] and got["out"].startswith("结论：还不能确定。")


def test_a_broken_check_lets_the_answer_through(tmp_path):
    text = "示例：select a from t"
    assert _node(tmp_path, text, fake="不是 JSON")["out"] == text
    assert _node(tmp_path, text, script=tmp_path / "missing.py")["out"] == text


def test_only_wellformed_ledger_paths_are_passed(tmp_path):
    text = "示例：select a from t"
    ok = _node(tmp_path, text, ledger="/state/evidence/k/L.json", fake='{"ok": true}')
    assert ok["calls"][0][1][-2:] == ["--ledger", "/state/evidence/k/L.json"]
    for bad in ("relative.json", "/state/../etc/x.json", "/state/x.txt", 3):
        assert "--ledger" not in _node(tmp_path, text, ledger=bad, fake='{"ok": true}')["calls"][0][1]


def test_tool_scope_wires_the_check_into_text_completion():
    scope = (_PLUGINS / "tool-scope.js").read_text(encoding="utf-8")
    assert 'import { wlExitText, wlSuspect } from "./wl-exit.js"' in scope
    assert "const written = await turns.writtenLedger(input)" in scope
    assert "wlExitText(text, written || await turns.ledgerFile(input), {append: Boolean(written)})" in scope
    turn = (_PLUGINS / "diagnosis-turn.js").read_text(encoding="utf-8")
    assert "async ledgerFile(" in turn and "async writtenLedger(" in turn and "prev?.ledgers?.[final.ledger] || prev?.file" in turn
    assert "file: pending.file, written: true" in turn, "截止收尾时模型写的正文同样补齐 / 还原申请区块"
    assert "const text = answer || output.text" in scope, "本地交付的终答也过出口检查"
    assert '"/opt/agent/config/opencode/skills/common/evidence/wl_answer.py"' in (_PLUGINS / "wl-exit.js").read_text(
        encoding="utf-8"), "镜像里技能公共代码的位置(与 deferred.py 同一目录)"



def test_a_written_diagnosis_answer_is_always_checked_with_append(tmp_path):
    """诊断轮写好的最终回答:不像 SQL 也起一次检查,并带上 --append-missing(漏掉的申请区块由代码补上)。"""
    plain = "结论：快照冲突为主，详见下文。"
    got = _node(tmp_path, plain, ledger="/state/evidence/k/L.json", fake='{"ok": true}', append=True)
    assert got["calls"][0][1][-3:] == ["--ledger", "/state/evidence/k/L.json", "--append-missing"]
    assert _node(tmp_path, plain, ledger=None, fake='{"ok": true}', append=True)["calls"] == [], "没有台账不补"
    assert _node(tmp_path, plain, ledger="/state/evidence/k/L.json", fake='{"ok": true}')["calls"] == []



def test_every_ledger_triaged_in_the_round_is_accepted(tmp_path):
    """一题问到两个实例、各自首诊:record / render 用本轮哪一份首诊台账都认,别的台账照旧拒。"""
    src = r"""
const {roundLedger} = await import(process.argv[2])
const pending = {ledger: "L2", file: "/s/e/b/L2.json", ledgers: {"L1": "/s/e/a/L1.json", "L2": "/s/e/b/L2.json"}}
console.log(JSON.stringify([roundLedger(pending, "L1"), roundLedger(pending, "/s/e/a/L1.json"), roundLedger(pending, "L2"),
  roundLedger(pending, "/s/e/c/L3.json"), roundLedger({ledger: "L2", file: "/x"}, "/x"), roundLedger({}, "L1")]))
"""
    proc = subprocess.run(["node", "--input-type=module", "-", (_PLUGINS / "diagnosis-turn.js").as_uri()], input=src,
                          text=True, capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == [True, True, True, False, True, False]
    turn = (_PLUGINS / "diagnosis-turn.js").read_text(encoding="utf-8")
    assert "const file = prev?.ledgers?.[final.ledger] || prev?.file" in turn, "按这次提交的那份台账核对申请区块"


def test_every_ledger_of_a_merged_answer_is_passed(tmp_path):
    """一题两实例合并写作:出口按本问题全部台账核对,逐个带 --ledger;重复与不合格的路径不传。"""
    files = ["/state/evidence/a/LA.json", "/state/evidence/b/LB.json", "/state/evidence/a/LA.json", "relative.json"]
    got = _node(tmp_path, "结论：两个实例分别如下。", ledger=files, fake='{"ok": true}', append=True)
    assert got["calls"][0][1][2:] == ["--ledger", files[0], "--ledger", files[1], "--append-missing"]
    assert _node(tmp_path, "结论。", ledger=["relative.json"], fake='{"ok": true}', append=True)["calls"] == []
