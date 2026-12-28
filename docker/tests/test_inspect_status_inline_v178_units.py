"""巡检状态注释接在正文句尾(同一行)时只留最后一行那一条(v1.7.8;插件 inspect-turn.js 用 node 跑真实插件)。

现场:模型把「<!-- inspect-status {…} -->」直接接在「查不了的部分」最后一句后面;插件补注释只认独占一行的注释,
句尾那条没去掉又补了一行,正文里两条状态注释;归档拼 report.md 时同样只去独占一行的,对外报告的结构检查
(恰好一条状态注释)判成损坏。
钉住:
  · 插件:句尾的状态注释去掉,句子本身保留,最后一行补上与 status.json 一致的那条,全文只有一条;
  · 插件:句尾一条、最后一行一条(都对)也算不完整,改成只剩最后一行那条;
  · 归档:正文里句尾的状态注释去掉,报告里只有分界线后的那一条,对外结果照常过检查。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "docker/opencode-plugins/inspect-turn.js"
for base in ("agent", "docker"):
    sys.path.insert(0, str(ROOT / base))
from common.inspect import naming  # noqa: E402
from inspectlib import brief  # noqa: E402

SID = "ses_plugin0002"
T0 = 1_765_417_512_000
TRIGGER = json.dumps({"instance": "10.0.0.9", "deadline_s": 300})
STATUS = {"folder": "2026-12-27/巡检_10.0.0.9_DAILY-20261227_102034_in0002", "status": "issues", "top_severity": "P1",
          "alert_verdict": "n/a", "needs_human": 0, "unchecked": [], "elapsed_s": 170, "fallback": False}
LAST = "库内健康检查脚本取不到文件系统剩余空间，实例级总容量与使用率已通过存储使用信息接口补充核实。"
BODY = "**结论**\n\nP1：慢 SQL 平均耗时超阈值，建议由 DBA 做执行计划分析。" * 6 + "\n\n**查不了的部分**\n\n" + LAST

HARNESS = r"""
import cp from "node:child_process"
import fs from "node:fs"
import {syncBuiltinESMExports} from "node:module"
const [moduleUrl] = process.argv.slice(2)
const params = JSON.parse(fs.readFileSync(0, "utf8"))
cp.execFileSync = () => ""
syncBuiltinESMExports()
Date.now = () => params.start
const mod = await import(moduleUrl)
const hooks = await mod.GsdbInspectTurn({})
const results = []
for (const step of params.steps) {
  const output = step.output || {}
  await hooks[step.hook](step.input || {}, output)
  results.push(output)
}
console.log(JSON.stringify(results))
"""

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")


def _final_texts(tmp_path, texts):
    work = tmp_path / "work" / SID
    work.mkdir(parents=True)
    (work / "status.json").write_text(json.dumps(STATUS, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    steps = [
        {"hook": "event", "input": {"event": {"type": "session.created", "properties": {
            "info": {"id": SID, "title": "DAILY-1", "time": {"created": T0}}}}}},
        {"hook": "chat.message", "input": {"sessionID": SID, "agent": "inspector"},
         "output": {"message": {"role": "user", "agent": "inspector"}, "parts": [{"type": "text", "text": TRIGGER}]}},
    ] + [{"hook": "experimental.text.complete", "input": {"sessionID": SID}, "output": {"text": t}} for t in texts]
    script = tmp_path / "harness.mjs"
    script.write_text(HARNESS, encoding="utf-8")
    proc = subprocess.run(["node", str(script), PLUGIN.as_uri()],
                          input=json.dumps({"start": T0 + 170_000, "steps": steps}), capture_output=True, text=True,
                          env={**os.environ, "INSPECT_WORK": str(tmp_path / "work")}, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return [r["text"] for r in json.loads(proc.stdout)[2:]]


def _single_trailing(text, comment):
    lines = [line for line in text.split("\n") if line.strip()]
    return lines[-1] == comment and text.count("inspect-status") == 1


def test_plugin_drops_a_comment_glued_to_the_last_sentence(tmp_path):
    comment = naming.render_status_comment(STATUS)
    [out] = _final_texts(tmp_path, [BODY + comment])
    assert _single_trailing(out, comment)
    assert LAST + "\n" in out


def test_plugin_treats_glued_plus_trailing_comment_as_not_intact(tmp_path):
    comment = naming.render_status_comment(STATUS)
    [out] = _final_texts(tmp_path, [BODY + " " + comment + "\n\n" + comment + "\n"])
    assert _single_trailing(out, comment)
    assert LAST + "\n" in out


def test_plugin_drops_a_wrong_comment_glued_mid_body(tmp_path):
    comment = naming.render_status_comment(STATUS)
    wrong = comment.replace('"P1"', '"P0"')
    [out] = _final_texts(tmp_path, ["**结论**\n\nP1：慢 SQL 超阈值。" + wrong + "\n\n" + BODY])
    assert _single_trailing(out, comment) and '"P0"' not in out


def test_archived_report_keeps_only_the_comment_after_the_rule():
    st = dict(STATUS)
    comment = naming.render_status_comment(st)
    raw = brief.render(BODY + comment + "\n\n" + comment + "\n", st, {})
    before, after = raw.split("\n" + brief.RULE + "\n")
    assert raw.count(brief.MARK) == 1 and before.rstrip("\n").endswith(LAST)
    assert brief.checked(after) == st
