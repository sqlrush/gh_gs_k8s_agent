"""给用户的正文里,数字和对象名不包反引号(v1.7.7 P6,docker/opencode-plugins/answer-tone.js 的 cleanAnswer)。

起因(v1.7.6 H-WL-03):回答写「`82` 个」,程序检查按「82 个」比对没认出来;行内代码里只有一个数字或一个对象名时,
反引号在给用户的正文里没有意义。钉住:
  · 行内代码里只有一个数字(可带千分位、小数、单位)或一个对象名(可带模式名、库名前缀)时去掉反引号,里面的字一字不动;
  · 命令、SQL、带空格或符号的写法、文件名、参数赋值、编号照留反引号;
  · 代码块、申请区块、HTML 注释里的一律不动;事实数字集合不变,不触发「对不上就原样交付」。"""
import json
import pathlib
import shutil
import subprocess

import pytest

_PLUGINS = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins"
_TONE = (_PLUGINS / "answer-tone.js").as_uri()

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

_CLEAN = r"""
import fs from "node:fs"
const {cleanAnswer, factNumbers} = await import(process.argv[2])
const cases = JSON.parse(fs.readFileSync(0, "utf8"))
console.log(JSON.stringify(cases.map(text => {
  const r = cleanAnswer(text)
  return {text: r.text, changed: r.changed, reverted: Boolean(r.reverted), before: factNumbers(text), after: factNumbers(r.text)}
})))
"""


def _clean(tmp_path, texts):
    script = tmp_path / "run.mjs"
    script.write_text(_CLEAN, encoding="utf-8")
    proc = subprocess.run(["node", str(script), _TONE], input=json.dumps(texts), text=True, capture_output=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    for case in out:
        assert case["before"] == case["after"] and not case["reverted"], case
    return out


def test_plain_numbers_and_object_names_lose_their_backticks(tmp_path):
    pairs = [
        ("全局索引失效的分区表有 `82` 个。", "全局索引失效的分区表有 82 个。"),            # H-WL-03 原样
        ("最老事务已持续 `1,234.5` 秒，占用 `3.2 GB`、`30.5%`。", "最老事务已持续 1,234.5 秒，占用 3.2 GB、30.5%。"),
        ("表 `acct.t_trade` 的索引 `ix_trade_no` 不可用。", "表 acct.t_trade 的索引 ix_trade_no 不可用。"),
        ("库 `coredb` 上 `trade.t_order` 的外键 `fk_ord_c01`。", "库 coredb 上 trade.t_order 的外键 fk_ord_c01。"),
        ("参数 `work_mem` 当前 `64MB`。", "参数 work_mem 当前 64MB。"),
        ("视图 `pg_catalog.pg_stat_activity` 里有 `12` 行。", "视图 pg_catalog.pg_stat_activity 里有 12 行。"),
        ("等待 `-1` 表示没有上限。", "等待 -1 表示没有上限。"),
    ]
    out = _clean(tmp_path, [a for a, _ in pairs])
    assert [c["text"] for c in out] == [b for _, b in pairs]
    assert all("行内代码" in c["changed"] for c in out)


def test_code_like_spans_keep_their_backticks(tmp_path):
    texts = [
        "执行 `SELECT count(*) FROM acct.t_trade` 核对行数。",
        "用 `kb.py show S2-20250120` 看全文，脚本在 `diagnose.py` 里。",
        "把 `lock_timeout = 5s` 写进会话，或 `work_mem=64MB`。",
        "调用 `pg_terminate_backend(12345)` 由 DBA 执行。",
        "带 `--session h1` 重跑；路径 `/data/gsdb_home`。",
        "编号 `E12` 与申请 `P-20261217-abc123`、条目 `#8021`。",
        "地址 `127.0.0.1:5432`，版本 `505.2.1`。",
        "`ALTER TABLE acct.t_trade SET LOGGED` 不受支持。",
    ]
    out = _clean(tmp_path, texts)
    assert [c["text"] for c in out] == texts
    assert all("行内代码" not in c["changed"] for c in out)


def test_code_blocks_proposals_and_comments_are_left_alone(tmp_path):
    pieces = [
        "```sql\nSELECT 1 FROM t WHERE a = `82`\n```",
        "<!-- 模板标记 `82` `t_order` -->",
        "### 建议加入白名单的 SQL（申请编号 P-20261217-abc123）\n\n**为什么需要**\n- 现在缺什么：表 `acct.t_trade` 的 `82` 个分区\n\n"
        "**SQL**（只读；`{{ }}` 为参数）\n```sql\nSELECT 1\n```\n",
    ]
    for piece in pieces:
        text = "共 `82` 个。\n\n" + piece + "\n"
        got = _clean(tmp_path, [text])[0]["text"]
        assert got == "共 82 个。\n\n" + piece + "\n", got


def test_unwrapped_text_is_not_reworded_by_later_rules(tmp_path):
    """去掉反引号的只是外壳:里面的字照旧不受后面的口吻清理影响(与原先放在行内代码里一样)。"""
    got = _clean(tmp_path, ["本次写作素材里，对象 `t_material` 有 `0` 行。"])[0]
    assert "t_material" in got["text"] and " 0 行" in got["text"] and "`" not in got["text"], got
