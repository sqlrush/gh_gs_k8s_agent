"""v1.7.2 rc9:回答给了处置却没交代「人工执行」时,在处置那一节末尾补一句(answer-tone.js ensureManual)。

本助手只读,处置一律由人经审批后执行。写作偶尔整段漏掉(只写「由应用方核对并更新……」),出口补上;
已经写到「人工」的、没有处置小标题的都不动;补在处置那一节末尾,不进申请区块、不挪别的小节。
"""
import json
import pathlib
import shutil
import subprocess

import pytest

_PLUGINS = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins"
_TONE = (_PLUGINS / "answer-tone.js").as_uri()

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

_RUN = r"""
import fs from "node:fs"
const {ensureManual, MANUAL_NOTE} = await import(process.argv[2])
const cases = JSON.parse(fs.readFileSync(0, "utf8"))
console.log(JSON.stringify({note: MANUAL_NOTE, out: cases.map(t => ensureManual(t))}))
"""


@pytest.fixture()
def _ensure(tmp_path):
    def run(*texts):
        script = tmp_path / "run.mjs"
        script.write_text(_RUN, encoding="utf-8")
        r = subprocess.run(["node", str(script), _TONE], input=json.dumps(texts), text=True, capture_output=True,
                           timeout=60)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout.strip().splitlines()[-1])
        return data["note"], data["out"]
    return run


def test_note_goes_to_the_end_of_the_disposal_section_before_the_next_heading(_ensure):
    text = ("**潜在根因**\n\n账号口令与库内不一致。\n\n**处置方向**\n\n由应用方核对并更新连接配置。\n\n"
            "**下一步**\n\n查口令变更记录。\n")
    note, [out] = _ensure(text)
    assert "人工执行" in note and not any(ch.isdigit() for ch in note)
    assert out == ("**潜在根因**\n\n账号口令与库内不一致。\n\n**处置方向**\n\n由应用方核对并更新连接配置。\n\n"
                   + note + "\n\n**下一步**\n\n查口令变更记录。\n")


def test_note_stays_out_of_the_whitelist_request_block(_ensure):
    text = ("**处置方向**\n\n若确认是恢复冲突，由应用方拆分长报表。\n\n"
            "### 建议加入白名单的 SQL（申请编号 P-20261218-d1f327）\n\n**为什么需要**\n- 缺分项计数\n")
    note, [out] = _ensure(text)
    assert out.index(note) < out.index("### 建议加入白名单的 SQL")
    assert out.endswith("### 建议加入白名单的 SQL（申请编号 P-20261218-d1f327）\n\n**为什么需要**\n- 缺分项计数\n")


def test_note_is_appended_when_the_disposal_section_ends_the_answer(_ensure):
    note, [out] = _ensure("**止血（P0）**\n\n先由应用方提交或回滚该事务。\n\n\n")
    assert out == "**止血（P0）**\n\n先由应用方提交或回滚该事务。\n\n" + note + "\n"


@pytest.mark.parametrize("text", [
    "**处置方向**\n\n由 DBA 经审批后人工执行。\n",                      # 已经写到人工
    "**止血（P0）**\n\n需人工执行。\n\n**根治（P1）**\n\n调整事务边界。\n",   # 全文有一处就够
    "**结论**\n\n当前是主库。\n",                                         # 只答事实
    "**潜在根因**\n\n还差日志。\n\n**下一步**\n\n取日志。\n",               # 只给下一步取证
    "",
])
def test_answers_that_already_say_it_or_give_no_disposal_are_unchanged(_ensure, text):
    _, [out] = _ensure(text)
    assert out == text


def test_artificial_intelligence_is_not_manual_execution(_ensure):
    note, [out] = _ensure("**处置建议**\n\n用人工智能平台复核告警。\n")
    assert note in out
