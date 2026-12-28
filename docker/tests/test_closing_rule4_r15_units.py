"""第 15 轮 R2:截止收尾写作要求第 4 条(turn-closing.js CLOSING_RULES)与收尾答复的改库语句拦截。

第 14 轮 D5/K2 五要素失分里 38 张是收尾转述票:素材(降级模板)的下一步写了风险、回退、复验,第 4 条的
「只说方向和执行方……不给处置方案的细节」让模型把它们一并删掉(H-WLC-02-gold CkURBiA 素材里有「完成后复查可用标志、
执行计划与同一查询耗时」;H-WLG-05 KiRKhRD、H-WLG-03-L0 KhV6WJy 素材没给做法,模型照规则只写了方向);
CkURBiA 已实测 ux_trade_no 的 indisusable 为否,收尾仍写成「若最终确认是 ux_trade_no ……不可用」。

现在第 4 条保留「附条件、不写语句、不写成已确定」三条约束,改成素材里写了风险、回退、复验的照原句保留,
素材没写的不自己编,不写 SQL;素材里已经实测到的状态不改写成「若确认」。照原句保留时模型可能把改库语句一起抄进来:
收尾答复(只是模型写的那份,兜底文本不动)里行内代码或代码块是改库语句的去掉,白名单申请区块原样不动。
"""
import json
import pathlib
import shutil
import subprocess

import pytest

_PLUGINS = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins"
_CLOSING = (_PLUGINS / "turn-closing.js").as_uri()

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

_RUN = r"""
import fs from "node:fs"
const closing = await import(process.argv[2])
const {texts, fallback} = JSON.parse(fs.readFileSync(0, "utf8"))
const out = []
for (const text of texts) {
  const send = async () => text === null ? new Response(null, {status: 503})
    : Response.json({choices: [{message: {role: "assistant", content: text}, finish_reason: "stop"}]})
  out.push((await closing.closingAnswer(send, {}, fallback, Date.now() + 60000)).text)
}
console.log(JSON.stringify({rules: closing.CLOSING_RULES, out}))
"""


def _closing(tmp_path, texts, fallback="兜底"):
    script = tmp_path / "run.mjs"
    script.write_text(_RUN, encoding="utf-8")
    proc = subprocess.run(["node", str(script), _CLOSING], input=json.dumps({"texts": texts, "fallback": fallback}),
                          text=True, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


# H-WLC-02-gold CkURBiA 的收尾素材:降级模板索引线索的下一步(degraded._site_clue,风险、复验都在原句里)
_CKURBIA_STEP = ("请 DBA 核对索引范围、维护记录和前后执行计划。若确认该索引不可用且影响查询，评估锁等待、磁盘空间和回退方案，"
                 "经审批后在维护窗口人工执行重建。完成后复查可用标志、执行计划与同一查询耗时。")

# H-WLG-03-L0 KhV6WJy 收尾答复的申请区块(节选,编号与登记语句照原文)
_KHV6WJY_BLOCK = (
    "### 建议加入白名单的 SQL（申请编号 P-20261225-991fef）\n\n"
    "**为什么需要**\n- 现在缺什么：白名单里没有能读 pg_trigger 的条目，当前无法确认触发器定义与启用状态\n\n"
    "**SQL**（只读；`{{ }}` 为参数）\n```sql\nSELECT n.nspname AS schema_name, t.tgname AS trigger_name, t.tgenabled AS tg_enabled "
    "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE NOT t.tgisinternal LIMIT {{limit}};\n```\n- 参数：`limit`，整数，返回行数上限，例如 `50`\n\n"
    "判读确认后的处置（由 DBA 经审批后人工执行）：`ALTER TABLE acct.t_account ENABLE TRIGGER trg_journal`\n\n"
    "**登记语句**（交给 GRMP 团队导入白名单；导入后再问同一问题即可自动使用）\n```sql\n"
    "INSERT INTO grmp.script_config (id, script_type, script_name) VALUES (grmp.script_config_seq.nextval, 'SQL', "
    "'ext.pg_trigger_991fef');\n```")

# H-WLG-05 KiRKhRD 收尾答复的附条件处置方向(原文,没有语句)
_KIRKHRD_DIRECTION = (
    "附条件的处置方向：若确认数据确实缺失且上游可重放，由业务方先核实源数据、批次边界、备份与幂等性，"
    "经审批后人工从源头重跑汇总或补数并核对行数与业务合计；若必须持久化保存，需由 DBA 评估日志、空间和锁影响，"
    "经审批后在维护窗口人工改为普通持久表。")


def test_rule4_keeps_the_materials_risk_rollback_and_verify_sentences(tmp_path):
    """CkURBiA:素材下一步里的风险、复验照原句保留;不再要求「只说方向和执行方」「不给处置方案的细节」。"""
    rules = _closing(tmp_path, [])["rules"]
    assert "素材下一步里写了风险、回退、复验的，照原句保留" in rules
    assert "素材没写的不自己编" in rules and "不写 SQL" in rules
    assert "只说方向和执行方" not in rules and "不给处置方案的细节" not in rules
    # 三条约束还在:附条件、不写语句、不写成已确定;素材没写明已确证的根因不写成已确证(v1.7.8 起素材写明的照写)
    assert "附条件的处置方向（「若确认是……，由谁经审批后人工执行……」）" in rules
    assert "不写任何会改动数据库的语句或命令" in rules and "不写成已确定的处置" in rules
    assert "素材没写明已确证的原因，一律不得写成已确证的根因" in rules and "重启" not in rules
    assert "完成后复查" in _CKURBIA_STEP                       # 夹具本身带复验:规则要它留下


def test_rule4_does_not_turn_measured_states_into_if_confirmed(tmp_path):
    """CkURBiA:indisusable 已实测为否,收尾仍写「若最终确认是 ux_trade_no ……不可用」。"""
    rules = _closing(tmp_path, [])["rules"]
    assert "素材里已经实测到的状态" in rules and "不改写成「若确认」" in rules


def test_closing_answer_drops_a_copied_inline_statement_and_keeps_the_sentence(tmp_path):
    """照原句保留时连带抄进来的行内改库语句去掉,句子本身和复验留着;只读代码、列名不动。"""
    copied = ("**下一步**\n\n建议由 DBA 核对 acct.t_trade 上 ux_trade_no 的完整索引定义。本次已读到 ux_trade_no 不可用"
              "（indisusable 为否）；若确认它影响按 trade_no 的查询，评估锁等待、磁盘空间和回退方案，经审批后在维护窗口人工执行重建："
              "`REINDEX INDEX acct.ux_trade_no`。完成后复查可用标志、执行计划与同一查询耗时。")
    alone = "**处置方向**\n\n- 若确认序列落后，由 DBA 经审批后人工推进序列。\n- `SELECT setval('acct.seq_order', 1001)`\n- 完成后复查新单号。"
    readonly = "已读到 `acct.t_trade` 的 `update_time` 列；可用 `SELECT indisusable FROM pg_index` 复核。"
    out = _closing(tmp_path, [copied, alone, readonly])["out"]
    assert out[0] == copied.replace("：`REINDEX INDEX acct.ux_trade_no`", "")
    assert out[1] == "**处置方向**\n\n- 若确认序列落后，由 DBA 经审批后人工推进序列。\n- 完成后复查新单号。"
    assert out[2] == readonly


def test_closing_answer_drops_a_changing_fence_but_keeps_the_proposal_block(tmp_path):
    """KhV6WJy:处置方向里自写的改库代码块去掉、引出它的冒号收成句号;申请区块里的只读 SQL、处置行和登记语句一字不动。"""
    text = ("**处置方向**\n\n若确认是 acct.t_account 上的写流水触发器被禁用，由 DBA 经变更审批后人工启用触发器：\n\n"
            "```sql\nALTER TABLE acct.t_account ENABLE TRIGGER trg_journal;\n```\n\n并核实停写期间缺失流水的补录范围。\n\n"
            + _KHV6WJY_BLOCK)
    (out,) = _closing(tmp_path, [text])["out"]
    assert out == ("**处置方向**\n\n若确认是 acct.t_account 上的写流水触发器被禁用，由 DBA 经变更审批后人工启用触发器。\n\n"
                   "并核实停写期间缺失流水的补录范围。\n\n" + _KHV6WJY_BLOCK)


def test_closing_answer_without_statements_and_the_fallback_are_unchanged(tmp_path):
    """KiRKhRD:没有语句的处置方向原样交付;写作失败交的兜底文本(代码生成,可带申请区块的处置行)不过这道拦截。"""
    insert = _KIRKHRD_DIRECTION + "\n\n`INSERT INTO rpt.t_summary_mid SELECT * FROM rpt.t_summary_src`\n\n**下一步**\n\n- 核对行数。"
    fallback = "**下一步**\n\n判读确认后的处置（由 DBA 经审批后人工执行）：`REINDEX INDEX acct.ux_trade_no`"
    out = _closing(tmp_path, [_KIRKHRD_DIRECTION, insert, None], fallback)["out"]
    assert out[0] == _KIRKHRD_DIRECTION
    assert out[1] == _KIRKHRD_DIRECTION + "\n\n**下一步**\n\n- 核对行数。"
    assert out[2] == fallback
