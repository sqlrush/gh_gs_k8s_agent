"""回答出口去掉写给写作者的原话(docker/opencode-plugins/answer-notes.js,以及 answer-tone.js 里换说法的 NOTE_RULES)
与素材源码逐字一致:

  · agent/common 下九个文件(readings.py、renderer.py、grounding.py、wl_proposals.py、asked.py、playbook.py、wl/match.py、
    degraded.py、defect_writing.py)里每个带中文的
    字符串常量都归了类:写给写作者的(answer-notes.js 逐字照删的原话、WRITER_NOTES 里换说法的)、给用户的事实(FACTS)、
    拼句用的标签与片段(LABELS;不超过 6 个汉字的短词不用列)。写作侧新加或改了措辞、删了句子都在这里失败;
    「写作要求」条目只要以原文交给模型,就算写给写作者的话;截止收尾的写作要求(本目录 turn-closing.js 的 CLOSING_RULES)
    登记的条目按插件导出的常量逐字核对;
  · 每条原话(含切出的分句)单独成行、句中、逗号之后照抄都去掉;紧贴在别的字词上的不动(「如果……了」不截半句);
  · 事实常量里不含原话,照抄进正文一字不动;写给写作者的常量照抄进正文后不留原话,也不触发「数字对不上就原样交付」
    (原话里的「最多 3 个」「P0/P1」随原话去掉)。
"""
import ast
import json
import pathlib
import re
import shutil
import subprocess

import pytest

_PLUGINS = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins"
_TONE = (_PLUGINS / "answer-tone.js").as_uri()
_NOTES = (_PLUGINS / "answer-notes.js").as_uri()
_COMMON = _PLUGINS.parents[1] / "agent/common"
_CJK = re.compile(r"[\u3400-\u9fff]")
_REGEX_SHAPE = re.compile(r"\\|\||\(\?")        # 正则写法的常量(取数用的),不是素材里的句子
_SHORT = 6                                       # 不超过这么多汉字的常量是词或标签,不用逐个列
_SOURCES = ("evidence/readings.py", "evidence/renderer.py", "evidence/grounding.py", "evidence/wl_proposals.py",
            "evidence/asked.py", "evidence/playbook.py", "wl/match.py", "evidence/degraded.py", "evidence/defect_writing.py",
            "evidence/action_writing.py", "evidence/bool_columns.py", "evidence/condition_rows.py",
            "evidence/audit_text.py", "triage/closeout.py", "evidence/missing_text.py", "triage/stopgap.py",
            "evidence/action_defaults.py", "evidence/persistent_state.py", "evidence/proof_combo.py")
# 本目录的插件:登记的条目要在它导出的这个常量里(截止收尾的答复也走出口清理)
_PLUGIN_SOURCES = {"turn-closing.js": "CLOSING_RULES"}
_FILL = {"%s": "甲乙", "%d": "7", "%.1f": "2.5", "%r": "'甲乙'"}

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")


def _node(tmp_path, source, payload):
    script = tmp_path / "run.mjs"
    script.write_text(source, encoding="utf-8")
    proc = subprocess.run(["node", str(script), _TONE, _NOTES], input=json.dumps(payload), text=True,
                          capture_output=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


_CLEAN = r"""
import fs from "node:fs"
const {cleanAnswer, factNumbers} = await import(process.argv[2])
const cases = JSON.parse(fs.readFileSync(0, "utf8"))
console.log(JSON.stringify(cases.map(text => {
  const r = cleanAnswer(text)
  return {text: r.text, changed: r.changed, reverted: Boolean(r.reverted)}
})))
"""


def _clean(tmp_path, texts):
    out = _node(tmp_path, _CLEAN, list(texts))
    assert not any(c["reverted"] for c in out), [c for c in out if c["reverted"]]
    return out


def _pairs(tmp_path, pairs):
    got = [c["text"] for c in _clean(tmp_path, [a for a, _ in pairs])]
    assert got == [b for _, b in pairs]


_NOTE_DATA = r"""
import fs from "node:fs"
const {NOTE_SOURCES, notePieces, scrubNotes} = await import(process.argv[3])
const texts = JSON.parse(fs.readFileSync(0, "utf8"))
const sources = Object.fromEntries(Object.entries(NOTE_SOURCES).map(([k, v]) => [k, v.map(e => typeof e === "string" ? e : e.text)]))
console.log(JSON.stringify({sources, pieces: notePieces(), scrubbed: texts.map(scrubNotes)}))
"""


def _notes(tmp_path, texts=()):
    return _node(tmp_path, _NOTE_DATA, list(texts))


def _literals(name):
    """该文件里非 docstring 的字符串常量:相邻字面量已由解析器拼成一条,f-string 取其中的字面段。"""
    tree = ast.parse((_COMMON / name).read_text(encoding="utf-8"))
    docs = {id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body
            and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
    return {node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs}


_PLUGIN_CONSTANTS = r"""
const names = JSON.parse(process.argv[2])
const out = {}
for (const [file, name] of Object.entries(names)) out[file] = (await import(new URL(file, process.argv[3])))[name]
console.log(JSON.stringify(out))
"""


def _plugin_constants(tmp_path):
    script = tmp_path / "plugin_constants.mjs"
    script.write_text(_PLUGIN_CONSTANTS, encoding="utf-8")
    proc = subprocess.run(["node", str(script), json.dumps(_PLUGIN_SOURCES), _PLUGINS.as_uri() + "/"],
                          text=True, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _sentences(name):
    return {s for s in _literals(name) if _CJK.search(s) and not _REGEX_SHAPE.search(s)}


def _instance(template):
    """%-格式串 → 正则,核对样例里确实是源码这句的现行措辞。"""
    pattern = re.escape(template)
    for spec, part in ((r"%\.1f", r"[\d.]+"), ("%d", r"\d+"), ("%s", r".*?"), ("%r", r".*?")):
        pattern = pattern.replace(spec, part)
    return re.compile(pattern)


def _filled(template, fill=None):
    """占位符换成样例值;fill 给了时 %s / %r 换成它(前后带空格的填法让原话的边界照常成立)。"""
    values = {**_FILL, **({"%s": fill, "%r": fill} if fill is not None else {})}
    return re.sub(r"%\.1f|%[sdr]", lambda m: values[m[0]], template)


def _segments(piece, least=8):
    """原话里的字面段(占位符、反引号包着的一段隔开),够长的才拿来核对「没留下」。"""
    return [s for s in re.split(r"`[^`\n]+`|%[sdr]", piece) if len(s) >= least]


# ---------------------------------------------------------------- 归类

_BLOCKED_RULE = ("正文如实写明白名单里有素材所列的现成条目（编号、名称）、因为什么不予执行：列在「能取到所需数据」一节的，"
                 "写明它能取到这项数据；列在「按名称看可能取得到」一节的，只写按名称看可能取得到、正文未知未核实，不写成能取到。"
                 "本轮已提交申请的，接着说明已提交申请。不要只写「取不到」或「白名单里没有」。")
_BY_NAME_TITLE = "### 白名单里按名称看可能取得到所需数据（正文未知、未核实）、不予执行的现成条目（正文如实说明，不写成能取到）"
_BY_NAME_LINE = "- 条目 #5（查看会话统计）：按名称看可能取得到，正文未知、未核实；不予执行，原因「正文未知」"
_VERIFIED_LINE = "- 条目 #7（查看会话统计）：不予执行，原因「非只读」"

# 换说法或带变体、由 answer-tone.js 的 NOTE_RULES 处理的写给写作者的话:(文件, 源码里的常量, [(照抄进正文的样例, 清理后), …])。
# 每组第一条样例照常量的现行措辞写,其余是只抄半句、换了位置或旧说法。
WRITER_NOTES = [
    ("evidence/readings.py", "### 读数与出处的口径（引用时照这里写）", [
        ("### 读数与出处的口径（引用时照这里写）\n- 计数 7。", "### 读数说明\n- 计数 7。"),
    ]),
    ("evidence/readings.py", "- %s：%s。各写各的时刻，不拼成一句，也不写成时段", [
        ("- 计数：10:00:00 为 3（E12）；10:05:00 为 5（E13）。各写各的时刻，不拼成一句，也不写成时段。",
         "- 计数：10:00:00 为 3；10:05:00 为 5。"),
    ]),
    ("evidence/readings.py", "；%s 到 %s 之间还在增加，引用时把前后两次读数都写出来", [
        ("- 白名单条目 #8 的 计数：2026-12-17 10:00:00 为 3（E12）；2026-12-17 10:30:00 为 9（E14）。各写各的时刻，"
         "不拼成一句，也不写成时段；2026-12-17 10:00:00 到 2026-12-17 10:30:00 之间还在增加，引用时把前后两次读数都写出来。",
         "- 白名单条目 #8 的 计数：2026-12-17 10:00:00 为 3；2026-12-17 10:30:00 为 9；"
         "2026-12-17 10:00:00 到 2026-12-17 10:30:00 之间还在增加。"),
    ]),
    ("evidence/readings.py", "；几次都停在 %s 不动，像是触到了某个上限：有对应上限读数的对照着写，没有的写成「%s触到了上限」，并说明还差哪项上限读数", [
        ("- 连接数：10:00:00 为 200（E3）；10:05:00 为 200（E4）；10:10:00 为 200（E5）。各写各的时刻，不拼成一句，"
         "也不写成时段；几次都停在 200 不动，像是触到了某个上限：有对应上限读数的对照着写，没有的写成「很可能触到了上限」，"
         "并说明还差哪项上限读数。",
         "- 连接数：10:00:00 为 200；10:05:00 为 200；10:10:00 为 200；几次都停在 200 不动，像是触到了某个上限。"),
        ("会话数两次都是 64；几次都停在 64 不动，像是触到了某个上限：有对应上限读数的对照着写，没有的写成「可能触到了上限」，"
         "并说明还差哪项上限读数。", "会话数两次都是 64；几次都停在 64 不动，像是触到了某个上限。"),
    ]),
    ("evidence/readings.py", "- %s（%s）：结果共 %s 行，素材只列出其中 %d 行；不要把列出的几行相加当合计，要总数就用结果里的合计或其他检查给出的总数。", [
        ("- 白名单条目 #12 锁等待（2026-12-17 10:00:00）：结果共 40 行，素材只列出其中 5 行；不要把列出的几行相加当合计，"
         "要总数就用结果里的合计或其他检查给出的总数。",
         "- 白名单条目 #12 锁等待（2026-12-17 10:00:00）：结果共 40 行，只列出了其中 5 行。"),
    ]),
    ("evidence/readings.py", "- 本轮执行过的白名单条目只有：%s。正文写「白名单条目 #编号 取到」只能用这几个编号，"
                    "其余读数按出自哪项检查（体检、锁等待、参数核对等）写。", [
        ("- 本轮执行过的白名单条目只有：白名单条目 #5 概况；白名单条目 #12 锁等待。正文写「白名单条目 #编号 取到」"
         "只能用这几个编号，其余读数按出自哪项检查（体检、锁等待、参数核对等）写。",
         "- 本轮执行过的白名单条目只有：白名单条目 #5 概况；白名单条目 #12 锁等待。"),
    ]),
    ("evidence/readings.py", "- 本轮没有执行过白名单条目：正文不要把任何读数写成出自某个白名单条目。", [
        ("- 本轮没有执行过白名单条目：正文不要把任何读数写成出自某个白名单条目。", "- 本轮没有执行过白名单条目。"),
    ]),
    ("evidence/readings.py", "- 本轮执行过 %s，但所引读数都不出自白名单条目：正文不要把任何读数写成出自某个白名单条目。", [
        ("- 本轮执行过 白名单条目 #8001 会话明细，但所引读数都不出自白名单条目：正文不要把任何读数写成出自某个白名单条目。",
         "- 本轮执行过 白名单条目 #8001 会话明细，但所引读数都不出自白名单条目。"),
    ]),
    ("evidence/readings.py", "；%s 远多于其余各项，据此写主要来源，并用这组对比排除其余方向", [
        ("- 白名单条目 #8（实例，2026-12-17 10:00:00）同一行的分项（都是累计值）：a=412、b=3、c=0；a 远多于其余各项，"
         "据此写主要来源，并用这组对比排除其余方向。",
         "- 白名单条目 #8（实例，2026-12-17 10:00:00）同一行的分项（都是累计值）：a=412、b=3、c=0；a 远多于其余各项。"),
    ]),
    ("evidence/readings.py", "；%s 远多于其余各项，这组对比是已确证根因的依据：开头照写「确认是 %s」，排除时照写「%s 可以排除」", [
        ("- 白名单条目 #8（实例，2026-12-17 10:00:00）同一行的分项（都是累计值）：a=412、b=3、c=0；a 远多于其余各项，"
         "这组对比是已确证根因的依据：开头照写「确认是 a」，排除时照写「b=3、c=0 可以排除」。",
         "- 白名单条目 #8（实例，2026-12-17 10:00:00）同一行的分项（都是累计值）：a=412、b=3、c=0；a 远多于其余各项。"),
        ("a=412、b=3、c=0，a 远多于其余各项。开头照写「确认是 a」，排除时照写「b=3、c=0 可以排除」。", "a=412、b=3、c=0，a 远多于其余各项。"),
        ("a 远多于其余各项；开头照写「确认是 a」，排除时照写「b=3、c=0 可以排除」。确认是 a，b=3、c=0 可以排除。",
         "a 远多于其余各项。确认是 a，b=3、c=0 可以排除。"),
    ]),
    ("evidence/readings.py", "- 定时作业 %s：只取到名字和运行时间，没有取到它执行的内容；正文不凭名字推断它做什么，"
                    "也不认定它就是用户说的某个作业，要对上还差它的执行内容。", [
        ("- 定时作业 job_a、job_b：只取到名字和运行时间，没有取到它执行的内容；正文不凭名字推断它做什么，"
         "也不认定它就是用户说的某个作业，要对上还差它的执行内容。",
         "- 定时作业 job_a、job_b：只取到名字和运行时间，没有取到它执行的内容；要对上还差它的执行内容。"),
    ]),
    ("evidence/readings.py", "- 知识库出处：正文只写本素材里列出的知识库条目；素材没有列出的规范、手册、案例，不写编号或出处。", [
        ("结论如下。\n- 知识库出处：正文只写本素材里列出的知识库条目；素材没有列出的规范、手册、案例，不写编号或出处。\n- 其余照旧。",
         "结论如下。\n- 其余照旧。"),
        ("以上都出自本次检查。知识库出处：正文只写本素材里列出的知识库条目；素材没有列出的规范、手册、案例，不写编号或出处。"
         "下一步看锁。", "以上都出自本次检查。下一步看锁。"),
        ("结论如下。\n- 知识库出处：正文只写本素材里列出的知识库条目。\n- 其余照旧。", "结论如下。\n- 其余照旧。"),
        ("以上都出自本次检查；素材没有列出的规范、手册、案例，不写编号或出处。", "以上都出自本次检查。"),
        ("规范 #3 要求先评估。素材没有列出的规范、手册、案例，不写编号或出处。", "规范 #3 要求先评估。"),
        ("出处只写本次检查，素材没有列出的规范、手册、案例，不写编号或出处，其余照旧。", "出处只写本次检查，其余照旧。"),
        ("- 本轮没有取到任何知识库条目：正文不写规范库、运维手册、历史案例的编号或出处。", "- 本轮没有取到任何知识库条目。"),
    ]),
    ("evidence/grounding.py", "（或白名单同一行按原因分项的计数里远多于其余各项、且故障时段内确实主要是它在增长的那一项"
                     "——同一行前后两次读数之间主要是它在增加，或统计重置就在故障前后——另配一条时间吻合的其他实测）", [
        ("要说成已确认，还需要将该对象和实际症状连起来的实测记录（或白名单同一行按原因分项的计数里远多于其余各项、"
         "且故障时段内确实主要是它在增长的那一项——同一行前后两次读数之间主要是它在增加，或统计重置就在故障前后——"
         "另配一条时间吻合的其他实测）。", "要说成已确认，还需要将该对象和实际症状连起来的实测记录。"),
    ]),
    # 跨对象那句的后半(v1.7.2 rc9 拆成 CROSS_CONDITION 常量,拼法不变;只在 evidence_ids 里的另见 answer-notes.js)
    ("evidence/grounding.py", "确证条件只引用与根因同一对象的读数，别的对象的读数放进 evidence_ids", [
        ("  要说成已确认还差的实测（用自己的话讲）：条件引用了另一个对象的记录（E5 的对象是 app-b）："
         "确证条件只引用与根因同一对象的读数，别的对象的读数放进 evidence_ids",
         "  要确认还差这些实测：条件引用了另一个对象的记录（对象是 app-b）"),
    ]),
    ("evidence/grounding.py", " 是配置上限；存在性、时段、量级和因果链请引用现象本身的实测记录", [
        ("还差：E9 是配置上限；存在性、时段、量级和因果链请引用现象本身的实测记录。", "还差：读数是配置上限。"),
    ]),
    ("evidence/renderer.py", "### 正文禁提的无关、未采用或已排除项", [          # 下面的条目还在:换说法,不整行去掉
        ("### 正文禁提的无关、未采用或已排除项\n- pid=4321\n- app.archive",
         "### 与本次问题无关、未采用或已排除的项\n- pid=4321\n- app.archive"),
    ]),
    ("evidence/renderer.py", "（含推断/估算值，正文引用该数值或结论时须写明「推断」或「估算」）", [
        ("约 3.2 GB（含推断/估算值，正文引用该数值或结论时须写明「推断」或「估算」）", "约 3.2 GB（含推断/估算值）"),
    ]),
    ("evidence/renderer.py", "  实测数据（请写入正文并讲清与基线/预期的对比及因果关系）：", [
        ("  实测数据（请写入正文并讲清与基线/预期的对比及因果关系）：", "  实测数据："),
    ]),
    ("evidence/renderer.py", "前面的处置没奏效时的升级做法（只说明升级路径，正文写成「若……，再由……」）", [
        ("前面的处置没奏效时的升级做法（只说明升级路径，正文写成「若……，再由……」）：若联系不上，再由 DBA 处理。",
         "前面的处置没奏效时的升级做法：若联系不上，再由 DBA 处理。"),
    ]),
    ("evidence/renderer.py", "  要说成已确认还差的实测（用自己的话讲）：", [
        ("  要说成已确认还差的实测（用自己的话讲）：缺现象发生时间与故障时段对得上的读数",
         "  要确认还差这些实测：缺现象发生时间与故障时段对得上的读数"),
    ]),
    ("evidence/renderer.py", "  还差什么才能确证（提交者）：%s", [
        ("  还差什么才能确证（提交者）：锁等待明细", "  还差什么才能确证：锁等待明细"),
    ]),
    ("evidence/wl_proposals.py", "### 本轮提交的白名单申请（在正文末尾原样附上，不改编号、SQL 与登记语句）", [
        ("### 本轮提交的白名单申请（在正文末尾原样附上，不改编号、SQL 与登记语句）\n- 申请 1 条", "### 本轮提交的白名单申请\n- 申请 1 条"),
    ]),
    ("evidence/wl_proposals.py", _BY_NAME_TITLE, [
        (_BY_NAME_TITLE + "\n" + _BY_NAME_LINE, "### 白名单里按名称看可能取得到所需数据（正文未知、未核实）、不予执行的现成条目\n" + _BY_NAME_LINE),
    ]),
    ("evidence/wl_proposals.py", "### 白名单里能取到所需数据、但不予执行的现成条目（正文如实说明）", [
        ("### 白名单里能取到所需数据、但不予执行的现成条目（正文如实说明）\n" + _VERIFIED_LINE,
         "### 白名单里能取到所需数据、但不予执行的现成条目\n" + _VERIFIED_LINE),
    ]),
    ("evidence/wl_proposals.py", _BLOCKED_RULE, [
        ("结论如下。\n- " + _BLOCKED_RULE + "\n- 其余照旧。", "结论如下。\n- 其余照旧。"),
        ("结论如下。\n" + _BLOCKED_RULE + "\n其余照旧。", "结论如下。\n其余照旧。"),
        ("条目 #5 不予执行。" + _BLOCKED_RULE + "下一步看锁。", "条目 #5 不予执行。下一步看锁。"),
        ("条目 #5 按名称看可能取得到，正文未知、未核实；列在「按名称看可能取得到」一节的，只写按名称看可能取得到、正文未知未核实，"
         "不写成能取到。", "条目 #5 按名称看可能取得到，正文未知、未核实。"),
        ("条目 #7 能取到这项数据，列在「能取到所需数据」一节的，写明它能取到这项数据。", "条目 #7 能取到这项数据。"),
        ("已提交申请 P-20261217-abc123；本轮已提交申请的，接着说明已提交申请。", "已提交申请 P-20261217-abc123。"),
        ("白名单里有条目 #7，但不予执行。不要只写「取不到」或「白名单里没有」。", "白名单里有条目 #7，但不予执行。"),
        ("条目 #7 不予执行。正文如实写明白名单里有素材所列的现成条目（编号、名称）、因为什么不予执行：列在「能取到所需数据」一节的，"
         "写明它能取到这项数据。", "条目 #7 不予执行。"),
    ]),
    ("wl/match.py", "视图 %s：白名单里没有能读它的条目；它和现象的关联比前面的视图弱，前面的数据够下结论就不用为它申请", [
        ("- 视图 pg_stat_bgwriter：白名单里没有能读它的条目；它和现象的关联比前面的视图弱，前面的数据够下结论就不用为它申请。",
         "- 视图 pg_stat_bgwriter：白名单里没有能读它的条目；它和现象的关联比前面的视图弱。"),
        ("pg_stat_bgwriter 没有条目能读，它和现象的关联比前面的视图弱，前面的数据够下结论就不用为它申请；结论不受影响。",
         "pg_stat_bgwriter 没有条目能读，它和现象的关联比前面的视图弱。结论不受影响。"),
    ]),
]

# 给用户的事实:照抄进正文也通顺,清理时一字不动。有样例的(文件, 常量, 样例)整段清理后逐字不变;只列常量的,逐字照删那一步不动它
FACT_NOTES = [
    ("evidence/readings.py", "（自 %s 统计重置以来的累计值）", "计数 415（自 2026-12-08 09:00:00 统计重置以来的累计值）。"),
    ("evidence/readings.py", "（自 %s 统计重置以来的累计值，约 %.1f 小时）", "计数 415（自 2026-12-17 08:00:00 统计重置以来的累计值，约 2.5 小时）。"),
    ("evidence/readings.py", "（自 %s 统计重置以来的累计值，约 %.1f 天，不是近几小时内的次数）",
     "计数 415（自 2026-12-08 09:00:00 统计重置以来的累计值，约 9.1 天，不是近几小时内的次数）。"),
    ("evidence/readings.py", "（累计值，起算不晚于 %s（实例上最近一次统计重置），至少约 %.1f 天，不是近几小时内的次数）",
     "计数 415（累计值，起算不晚于 2026-12-08 09:00:00（实例上最近一次统计重置），至少约 9.1 天，不是近几小时内的次数）。"),
    ("evidence/readings.py", "（自统计重置以来的累计值，起算时刻本次没有取到，不是近几小时内的次数）",
     "计数 415（自统计重置以来的累计值，起算时刻本次没有取到，不是近几小时内的次数）。"),
    ("evidence/readings.py", "（累计值，起算时刻不明，不是近几小时内的次数）", "计数 415（累计值，起算时刻不明，不是近几小时内的次数）。"),
    ("evidence/readings.py", "；前后读数相同，%s 到 %s 之间没有新增", "- 计数：10:00:00 为 3；10:30:00 为 3；前后读数相同，10:00:00 到 10:30:00 之间没有新增。"),
    ("evidence/readings.py", "；后一次比前一次小，中间多半重置过统计，不能拿来比", "- 计数：10:00:00 为 9；10:30:00 为 3；后一次比前一次小，中间多半重置过统计，不能拿来比。"),
    ("evidence/readings.py", "- %s（%s，%s）同一行的分项（都是累计值）：%s",
     "- 白名单条目 #8（实例，2026-12-17 10:00:00）同一行的分项（都是累计值）：a=412、b=3、c=0。"),
    ("evidence/readings.py", "%s 近 10 分钟还新开 %s 个", "订单更新那一类 近 10 分钟还新开 14 个。"),
    ("evidence/readings.py", "%s 近 10 分钟没有新开", "余额查询那一类 近 10 分钟没有新开。"),
    ("evidence/readings.py", "（最近一条也是 %s开始）", "余额查询那一类 近 10 分钟没有新开（最近一条也是 1.9 小时前开始）。"),
    ("evidence/playbook.py", "当前值本次未核对", "等待上限的当前值本次未核对。"),
    ("evidence/playbook.py", "- 参数只说明有没有发生冲突的条件，分不出是快照冲突还是锁冲突；要分清得看按冲突类型拆开的库级冲突计数。",
     "- 参数只说明有没有发生冲突的条件，分不出是快照冲突还是锁冲突；要分清得看按冲突类型拆开的库级冲突计数。"),
    ("evidence/grounding.py", "需要将该对象和实际症状连起来的实测记录", "还需要将该对象和实际症状连起来的实测记录。"),
    ("evidence/missing_text.py", "这个对象确实出现这一现象的读数", "还缺这个对象确实出现这一现象的读数。"),  # v1.7.7 从 renderer 挪出
    # 不经写作直接交给用户的兜底正文(public_answer 用 blocked_sentence),以及素材里每行的事实
    ("evidence/wl_proposals.py", "白名单里有按名称看可能取得到这项数据的现成条目（正文未知、未核实），不予执行：",
     "白名单里有按名称看可能取得到这项数据的现成条目（正文未知、未核实），不予执行：\n" + _BY_NAME_LINE),
    ("evidence/wl_proposals.py", "白名单里有能取到这项数据的现成条目，但不予执行：", "白名单里有能取到这项数据的现成条目，但不予执行：\n" + _VERIFIED_LINE),
    ("evidence/wl_proposals.py", "按名称看可能取得到，正文未知、未核实；", _BY_NAME_LINE),
    ("evidence/wl_proposals.py", "- 条目 #%s（%s）：%s不予执行，原因「%s」", _VERIFIED_LINE),
    ("wl/match.py", "按名称看可能取得到这项数据（正文未知、未核实）",
     "白名单条目 #5（查看会话统计）按名称看可能取得到这项数据（正文未知、未核实），不予执行：正文未知。"),
]
FACTS = {
    # 单次类指标的前后时段对比(v1.7.3 rc9):照抄进正文时出口只去掉条目编号,对比句和两段的止点留着
    "evidence/readings.py": {"- %s：前一时段 %s（%s） → 后一时段 %s（%s），约 %s 倍；分别止于 %s、%s。"},
    # 四个确证条件的说法(「现象发生时间与故障时段对得上的读数」等)v1.7.7 起在 evidence/missing_text.py
    "evidence/renderer.py": {
        "会话 %s 的事务与持锁采样。%s。%s", " 写锁数为该会话合计，本条采样未按表统计。",
        "（仅影响窗口累计计数相减，不代替 gs_asp 样本尚未落表这一回看主因）", "潜在根因（共 %d 个，尚未确证）", "根因已确证（共 %d 个）",
        "本次没有能落地的处置建议，需要人工判断。", "- 变更计数的含义=窗口内活动；与本次根因的联系需另有直接证据",
        "- 本次巡检未报告待处理异常。", "巡检发现 %d 项待处理异常",
    },
    # 还差哪条确证条件的说法(v1.7.7 从 renderer 挪到 missing_text):给用户的话
    "evidence/missing_text.py": {
        "现象发生时间与故障时段对得上的读数", "它在问题里占多大分量的读数", "把它和用户看到的现象直接连起来的读数",
        "平台侧的记录（告警、监控曲线或节点状态）", "库内的实测读数",
    },
    # 「还不能确定根因」的兜底正文(v1.7.3 从 renderer 挪出):线索、方向、还差什么、下一步都是给用户的话
    "evidence/degraded.py": {
        "本批定义的列序对照仅供核实",
        "健康检查读到失效索引 %s 个",                    # 外键列序核对行的可用性读数(v1.7.7,gap_audit 的核对)
        "（客户端连接，不含内核后台线程）",               # 实例总连接取自首诊连接构成时的口径(v1.7.7 r15 WL-12)
        " 个会话等待。不能据此断言所有请求都在等同一行或同一页。",
        "。外层调用等待自治事务返回时会占用连接，可能造成应用连接池耗尽，仍需核实调用关系。",
        "。调大上限不能缓解此处排队。",
        "删除每一行父记录时都要检查子表引用，缺少有效的前导索引可能反复全表扫描子表，尚需用执行计划和耗时核实",
        "单次取消还需同一时段的日志或增量才能归因。",
        # 截止收尾里的生产变更(v1.7.7 r15 R1):风险、回退、复验取 action_defaults.elements
        "请 DBA 逐表核对模式、约束列序、索引有效性和实际访问路径。已匹配且有效可用的索引无需重复建设。",
        "本批未确认以外键列为前导覆盖的是 %s。由 DBA 经审批后人工执行：在维护窗口为这些子表补建以外键列为前导的索引，",
        "对核实后缺少前导覆盖且影响删除的子表，由 DBA 经审批后人工执行：在维护窗口补建以外键列为前导的索引，",
        "按相同批量复测删除的计划和耗时。",
        "累计分布已核实（%s，评估时段 %s）。",
        "请 DBA 核对索引范围、维护记录和前后执行计划。涉及分区维护时与正常局部索引对照检查全局索引是否同步维护。"
        "没有历史 DDL 不能确定失效原因。",
        "本次已实测该索引不可用。由 DBA 经审批后人工执行：在维护窗口重建 %s 的索引 %s，",
        "请应用方先核对批量调用与在线请求的并发，确认延后批量的影响并获批后，人工对批量任务限流。短事务会轮换持锁，逐个断开会引起重试。"
        "复查等待数、接口耗时和连接池空闲量后逐步恢复并发。"
        "若确认为取号行串行加锁，请评估序列或号段方案，先确认跳号风险和事务边界，再做同并发压测。",
        "请结合过程定义及加锁键确认热点范围",
        "库级限额检查的是新建连接，已有连接可继续使用。实例总连接数和库级限额统计范围不同，单凭上限无法判定拒绝连接的原因",
        "索引仍在目录里并不保证可用于查询，要核实变慢的语句原来是否依赖该索引",
        "若确认存在遗漏的事务结束路径，由应用负责人评审修复并人工执行发布，复查两次采样的变化。"
        "逐组确认业务结果，应用无法回收时，经审批由 DBA 人工执行会话清理，未提交的修改会回滚。"
        "请运维核对 idle_in_transaction_session_timeout 现值与配置基线是否一致，并评估正常长事务的影响。",
        "请 DBA 人工核对报错时同一库的连接总数、角色限额和服务端报错。",
        "库级限额耗尽时有两种做法。一是请应用负责人经发布审批后人工缩小连接池，",
        "二是由 DBA 评估容量、经审批后人工调整库级连接上限，", "不要直接调大实例参数。",
        "当前还不能确定根因（%s，评估时段 %s）。", "本次还没有取到能用来判断原因的实测读数",
        "目前最强的线索是事务中空闲的会话：%s 那次按语句归并取到 %d 个，其中 %d 个停在%s之后，约占 %.0f%%，近 10 分钟还新开了 %d 个。",
        "这指向执行这类语句的事务没有及时结束，但还不能据此下结论", "目前最强的线索是当前阻塞采样记录：“%s”。",
        "这说明此刻确实有会话在等锁，但持锁的事务为什么迟迟没有结束还没有对上", "目前最强的线索指向「%s」%s。",
        "目前最强的线索是：%s。", "上，还不能据此下结论", "这些读数还不能据此下结论",
        "还差把这条线索和故障时段、影响直接对上的实测依据", "隔几分钟再取一次同样的读数，看是否随所报现象同步变化",
        "在 %s 至 %s 这段时间内的同口径读数", "在所问时段内的同口径读数",
        "还缺少能将具体对象与故障时段、影响联系起来的实测依据", "请补充故障时段对应对象的运行记录，以便核对因果关系。",
        "还差把知识库%s「%s」写明的适用条件与本次实测逐条对上", "还差把所引规范或案例原文写明的适用条件与本次实测逐条对上",
        "请 DBA 对照知识库%s「%s」写明的适用条件，逐条核对本次实测%s，条件都对上再采用其中的处置。",
        "请 DBA 对照所引规范或案例原文写明的适用条件，逐条核对本次实测%s，条件都对上再采用其中的处置。",
        "现有证据不足以支持针对故障对象的处置",
        "请先复核故障对象与拟采取措施之间的关系。",
        "请应用负责人核对执行%s的代码路径：业务完成时有没有提交、异常退出时有没有回滚、连接归还连接池前事务是否已经结束；"
        "隔几分钟再看一次按语句归并的事务中空闲会话，看这一类是否还在新开。",
        "请再取一次锁等待，核对这条阻塞链是否还在、等待的会话数有没有变化，并对照应用侧的请求日志确认持锁的事务为什么没有结束。",
        "请在问题再次出现时对%s再取一次同样的读数，并与当时的报错或耗时对照，看两者是否同步变化。",
    },
    # proof_errors 经 renderer.confirm_gaps 进素材「还差」:缺什么是事实(退回说明的写法提示在 WRITER_NOTES)
    "evidence/grounding.py": {
        "所指对象与存在性、因果或直接引用的实测对象不符", "实测因果链未关联提问涉及的对象或现象", "当前锁链或当前计划不能证明过去故障时段的根因",
        "所引实测记录不能证明该原因对问题有量级贡献", "需要表明该现象发生时间或持续区间的实测记录", "实测证据没有支持该机制：",
        "条件引用了另一个对象的记录",
    },
    "evidence/wl_proposals.py": {
        "以下数据目前取不到，已提交白名单申请，导入后再问同一问题即可补上。", "本问题台账里的白名单申请已达 %d 条上限,不再追加",
    },
    "evidence/asked.py": {
        "（DDL 对象目录里没看到）", "所问的上线 / 变更涉及的对象不含根因对象；统计信息不随应用版本回滚，回滚解决不了，要靠重新收集统计信息",
        "变更里有非主键索引 %s，它们建在哪张表、根因语句的计划用没用到，素材里没有直接证据：先核对再判断回滚是否有效（被删的索引回滚带不回来）",
    },
    "wl/match.py": {"白名单条目 #%s（%s）不予执行：%s。"},
    # 已知缺陷结论(v1.7.3):后备正文里规避措施那句的引子是给用户的话
    "evidence/defect_writing.py": {"先按规避措施处理：%s"},
    # 取数概况行引进确证条件时退回的前半(v1.7.3 rc9):说的是这条记录是什么,照抄进正文不动
    "evidence/condition_rows.py": {"%s 是白名单条目的取数概况（记的是参数和行数），不是读数"},
    # 截止收尾逐条写台账读数与未查项(v1.7.7,evidence/degraded.py 调用):都是给用户的话
    "triage/closeout.py": {
        "已取得 %d 条读数，逐条列在下面%s", "本次取得的 %d 条读数都没有落在%s上",
        "还缺少能把读数和所报现象落到同一个对象上的实测", "还缺少所问时段内的读数（此刻的采样代表不了当时）",
        "还差 %s 上与所报现象同口径的实测", "还差 %s 至 %s 这段时间内的读数，此刻的采样代表不了当时",
        "还差「%s」这一项读数", "还差「%s」等 %d 项读数",
        "%s，涉及写入路径上的 %s；这些对象各自的创建、修改时刻还没逐个核对", "写入靠触发器完成时，%s",
        "下一步先补查（只读）：%s。",
        "下一步：%s这项读数现有白名单取不到，已提交白名单申请（见下方申请区块），导入后再问同一问题即可补上。",
        "请在问题再次出现时对%s再取一次同样的读数（%s），并与当时的报错或耗时对照，看两者是否同步变化。",
        "下一步可直接执行的只读查证：%s。", "台账里已有的条目都还没有核实，不能当读数用", "此刻的整体体检读数",
    },
    # 各类生产变更的回退、风险与复验(v1.7.7 WP2,action_policy.complete 填进处置):兜底正文照抄,是给用户的话
    "evidence/action_defaults.py": {
        "一般不用回退；执行计划变差时恢复或锁定原来的统计信息",
        "上线或改配置后异常时，按发布流程回滚到上一版本或原配置",
        "不改业务数据，不用回退；影响业务时可以中止",
        "启用后报错或出现重复写入时重新禁用，并核对这期间的重复记录",
        "复查这张表的死元组数和最近一次清理时间",
        "建完核对索引有效、执行计划用上了它，再对比同一语句的耗时",
        "建索引期间占用 IO 和 CPU，普通建索引会挡住这张表的写入",
        "恢复作业或原来的并发即可，恢复前核对暂停期间漏跑的批次",
        "执行前记下对象当前的定义或取值，异常时按记下的恢复",
        "执行前记下序列当前值，校正有误时改回，并核对这期间取到的号",
        "执行后核对对象状态，复查原来的现象是否消失",
        "执行期间可能持锁、占用 IO，影响同表业务",
        "按参数的生效方式评估要不要重载或重启，以及对现有会话的影响",
        "提交或回滚后撤不回来，回滚掉的改动由应用重做",
        "撤不回来：未提交的改动会回滚，执行前要应用方确认可以放弃",
        "收集后核对估算行数与实际行数是否接近，复查同一语句的计划和耗时",
        "收集时要读表、增加 IO，统计更新后同类语句的执行计划可能改变",
        "改前记下当前值，效果不符或有副作用时改回原值",
        "效果不佳或拖慢写入时删除新建的索引；并发建索引失败会留下无效索引，要清理掉",
        "清理期间增加 IO，影响同表业务",
        "生效后核对参数取值，复查对应的指标",
        "补数前给涉及的数据留底，或在事务里执行、核对后再提交，出错时按留底恢复",
        "重建前记下索引定义；重建失败或异常时停下，按记下的定义重新创建",
        "需要时重新启用，并补齐停用期间漏写的记录",
        "按发布流程改回原来的连接池大小", "收紧后高峰时请求可能排队或超时", "复测新建连接和报错，观察高峰时的排队与超时",
        # v1.7.7 r15 R5:新增类别的回退,各类的风险与复验,固定句的五要素句式(兜底、收尾照抄,是给用户的话)
        "撤不回来：删掉的槽和它保留的位点都找不回；删前与下游负责人确认这个槽已经废弃，记下槽名、类型和输出插件，误删后按下游方案用记下的信息重建复制槽，再重新初始化订阅或同步",
        "执行前记下账号原有的授权；授错或范围过大时收回这次授予的权限，恢复到原来的授权",
        "改前记下原来的上限，调整后出现连接被拒或资源吃紧时改回原值",
        "新建普通表导数、核对后再切换表名，原表保留到复验通过；切换后异常时把表名换回原表，恢复原来的读写",
        "改动上线后可能出现新的报错、结果不一致或性能回退，先在测试环境验证，再按发布窗口上线",
        "上线后对比改动前后同一业务的结果和耗时，复查原来的现象是否消失",
        "暂停或降并发期间批次会积压，下游取数可能推迟",
        "暂停后复查锁等待或资源占用是否回落；恢复后核对漏跑的批次已经补跑",
        "推进值取小了还会再次冲突，推进期间仍在取号的会话可能拿到跳号",
        "推进后核对序列当前值大于表内最大键值，再重试原来失败的写入",
        "补数要写业务数据，重复补或补错会造成重复记录或合计不符",
        "补完核对行数和业务合计与上游一致，抽查没有重复记录",
        "重建期间会挡住这张表的写入（并发重建也要占用 IO 和额外的磁盘空间）",
        "重建后核对索引已经可用、执行计划用上了它，再对比同一语句的耗时",
        "启用后每次写入多执行一次触发器，触发器逻辑有误会让写入报错或重复写入",
        "启用后核对触发器状态已经生效，用一笔新写入核对只产生一笔流水",
        "停用期间触发器负责的写入会漏掉",
        "停用后核对触发器状态，恢复前统计停用期间漏写的记录",
        "未提交的改动会回滚，应用侧会收到连接断开的报错",
        "结束后复查该会话已经消失、阻塞或资源占用已经回落，应用重连正常",
        "调大上限会增加内存和进程开销，调小会让超出的新连接被拒绝；实例级上限要重启才能生效",
        "生效后核对新的上限，复测应用新建连接和报错，观察连接数与内存",
        "删错仍在用的槽会让下游丢失位点，只能重新初始化订阅或同步",
        "删后核对 catalog_xmin 开始推进、系统表的死元组随清理回收，保留的槽仍然活跃",
        "授权范围过大会让账号读写到不该碰的对象，只授所需的模式和表",
        "授权后用该账号重试原来报错的操作，并核对权限只覆盖所需的对象",
        "导数和切换表名期间要停写或锁表，数据量大时耗时长、额外占用一份空间",
        "切换后核对行数和业务合计与原表一致、表已经是普通持久表，再复查依赖这张表的业务",
        # v1.7.8:取消语句单列一类、不是上线改动的应用侧操作不再按发布流程回滚
        "撤不回来：语句已做的部分会回滚，执行前要应用方确认可以中断；需要时由应用方重新发起",
        "语句已做的部分会回滚，应用侧会收到语句被取消的报错", "取消后复查该语句已经结束、它占着的内存或锁已经释放",
        "改动前记下应用原来的做法，异常时由应用方恢复原来的做法", "应用侧改动会影响同一业务的请求，先在低峰验证",
        "改动后复查原来的现象是否消失，对比同一业务的报错和耗时",
        "风险是%s；关于回退，%s；复验：%s。",
    },
    # 截止收尾的「处置方向（需人工执行）」(v1.7.7,evidence/degraded.py 调用):止血而非根因、人工后备与回退,都是给用户的话
    "triage/stopgap.py": {
        "这一步是止血，不是根因结论：先控制住%s，根因仍按下面的下一步确证。", "%s，须经审批后人工执行。",
        "应用侧回收不了时，经应用方确认这些事务可以放弃后，由 DBA 人工结束这些空闲事务会话（未提交的改动会回滚），"
        "须取得针对这些会话的审批。",
        "提交或回滚一经执行不可撤销。", "提交、回滚或结束会话一经执行都不可撤销。", "结束会话一经执行不可撤销。",
        "取消一经执行不可撤销。", "取消或断开会话一经执行都不可撤销。", "暂停或降并发可以回退，恢复原来的并发即可。",
        "取消或撤回只是推迟这些操作，清理完成后重做即可。",
        "这条 DDL 还没拿到锁、没改动数据，取消后改到低峰重做即可。", "限流可以回退，恢复原来的节奏即可。",
    },
}

# 拼句用的标签、小标题、字段名与片段(超过 _SHORT 个汉字的才列):本身不是写给写作者的话,也不是独立成句的事实
LABELS = {
    "evidence/degraded.py": {
        " 库的连接上限 datconnlimit 为 ",
        " 个自治事务会话。",
        " 存在自治事务的短事务排队热点，根会话事务仅持续 ",
        "候选调用方及过程涉及 ",
        "本批未确认前导覆盖",
        "本次客户端连接 ",
    },
    "evidence/readings.py": {"自统计重置以来", "- 按语句归并的事务中空闲会话（%s 那一刻）：%s；%s。"},
    # 持久状态的类别说法(persistent_state.KINDS,填进写作要求与退回提示)与外键那一类的直接机制
    "evidence/persistent_state.py": {"索引不可用状态", "外键列缺前导索引的状态", "序列落后于表内最大键值的状态",
                                     "触发器被禁用的状态", "逐行外键检查全表扫描子表"},
    # 提示出错时只记的调试日志,不进正文
    "evidence/proof_combo.py": {"退回提示的现成确证组合核对失败", "退回提示的缺口核对失败"},
    # 处置方向的小标题与按对象类型拼句的对象说法(triage/stopgap.py KINDS)
    "triage/stopgap.py": {
        "**处置方向（需人工执行）**", "应用侧回收不了", "停在%s之后的 %d 个事务中空闲会话",
        "在同一对象上高频排队的批量作业（阻塞链根部 %s 的事务很短、持锁者在轮换）", "被重复拉起、两份相互等锁的同一过程（阻塞链根部 %s）",
        "被自动清理挡住的 DDL 或手工维护（%s）", "排在持锁会话后面的排他 DDL（%s）", "占着大量动态内存的长语句会话 %s",
        "长时间执行、以磁盘读写为主的语句会话 %s", "挡住备库回放的查询会话 %s", "推高日志生成的大批量写入会话 %s",
        "此刻集中占用 CPU 的语句 %s",
    },
    "evidence/renderer.py": {
        "已确认到哪一步", "还不能确定根因", "实例环境未记录", "巡检无待处理异常", "。已核对索引目录", " 缺少最终验证记录。",
        "，仅指当时的操作）：", "这条查询的%s列有%s", " 共同记录的对象或特征：", "- 旧案记下的处置禁忌（",
        "- 数据可信度提醒：%s", "### 与根因相关的时间线", "### 机制与环境行为补充", "### 建议的补充实测依据", "  模型补充数据解读：%s",
        "  机制与版本/参数展开：%s", "### 可留意但不用处理的观察项", "- 需讲清未采用的先例对照｜出处=", "### 待处理异常（按严重程度排序）",
        "- 未采用先例/规范说明：%s %s", "- 采用的历史案例（题名及出处）：%s",
        "「怎么做：」「为什么是它：」「做完看：」「做完后复查：」「复查：」「风险：」「实测：」「还差证据：」",
    },
    "evidence/grounding.py": {"已核对索引目录"},
    "evidence/wl_proposals.py": {"建议加入白名单的 SQL"},
    "evidence/asked.py": {"本次结论没有采用它", "它调用量持平、只受影响", "；现在的计划改走 %s", "- 台账里变更类读数涉及的对象=%s；根因对象=%s",
                          "现在索引目录里没有的索引[(（]实测[)）][:：]([^。]*)"},
    "wl/match.py": {"草稿里其余的数据", "过滤列 %s（条目里既不是参数也不在输出里）", "按「要什么」里点名的列 %s 配上（属于 %s）",
                    "「要什么」里的列 %s 属于 %s，已按 %s 加配"},
}


def _facts(name):
    return FACTS.get(name, set()) | {t for n, t, _ in FACT_NOTES if n == name}


def test_note_pieces_and_classified_constants_are_verbatim_in_the_source(tmp_path):
    sources = _notes(tmp_path)["sources"]
    assert set(sources) == set(_SOURCES) | set(_PLUGIN_SOURCES)
    plugins = _plugin_constants(tmp_path)
    for name, entries in sources.items():
        literals = [plugins[name]] if name in _PLUGIN_SOURCES else _literals(name)
        stale = [e for e in entries if not any(e in lit for lit in literals)]
        assert not stale, "%s 里没有这几句了,写作侧改了措辞:同步 answer-notes.js:%s" % (name, stale)
    for name, template, samples in WRITER_NOTES:
        assert template in _literals(name), "%s 里没有这句了:同步 NOTE_RULES 与 WRITER_NOTES:%s" % (name, template)
        assert _instance(template).search(samples[0][0]), template
    for name, template, sample in FACT_NOTES:
        assert template in _literals(name), (name, template)
        assert _instance(template).search(sample), template
    for name in _SOURCES:
        stale = (FACTS.get(name, set()) | LABELS.get(name, set())) - _literals(name)
        assert not stale, "%s 删了或改了这些句子,同步这里:%s" % (name, stale)


def test_every_chinese_constant_in_the_material_sources_is_classified(tmp_path):
    """七个文件里每个带中文的常量都归了类:新加或改了措辞的句子在这里失败,写给写作者的补进 answer-notes.js(或 NOTE_RULES),
    事实补进 FACTS,标签补进 LABELS。"""
    sources = _notes(tmp_path)["sources"]
    for name in _SOURCES:
        entries = sources.get(name, [])
        writer = {t for n, t, _ in WRITER_NOTES if n == name}
        known = writer | _facts(name) | LABELS.get(name, set())
        left = {s for s in _sentences(name) - known
                if len(_CJK.findall(s)) > _SHORT and not any(e in s for e in entries)}
        assert not left, "%s 有没归类的句子(写给写作者的补 answer-notes.js,事实补 FACTS,标签补 LABELS):%s" % (name, sorted(left))


def test_facts_and_labels_carry_no_writer_piece(tmp_path):
    facts = sorted({_filled(t) for name in _SOURCES for t in _facts(name)})
    data = _notes(tmp_path, facts)
    entries = [e for es in data["sources"].values() for e in es]
    for name in _SOURCES:
        for constant in _facts(name) | LABELS.get(name, set()):
            assert not any(e in constant for e in entries), (name, constant)
    assert data["scrubbed"] == facts, "事实照抄进正文,逐字照删那一步一字不动"


# ---------------------------------------------------------------- 照抄进正文的原话

_PIECE_CASES = r"""
import fs from "node:fs"
const {cleanAnswer} = await import(process.argv[2])
const {notePieces, scrubNotes} = await import(process.argv[3])
const fill = p => p.replace(/%\.1f/g, "2.5").replace(/%d/g, "7").replace(/%r/g, "'甲乙'").replace(/%s/g, "甲乙")
const isBracket = p => /^[（(【]/u.test(p) && /[）)】]$/u.test(p)
const filled = notePieces().map(fill)
const out = []
for (const piece of notePieces()) {
  const p = fill(piece)
  const kind = isBracket(piece) ? "bracket" : /^[，,；;：:、]/u.test(piece) ? "lead" : /[：:]$/u.test(piece) ? "colon" : "clause"
  const cases = {
    bracket: [[`### 结论${p}\n其余照旧。`, "### 结论\n其余照旧。"], [`结论如下${p}：其余照旧。`, "结论如下：其余照旧。"]],
    lead: [[`结论如下${p}。其余照旧。`, "结论如下。其余照旧。"]],
    colon: [[`结论如下。\n- ${p}其余照旧。`, "结论如下。\n- 其余照旧。"], [`结论如下。${p}其余照旧。`, "结论如下。其余照旧。"]],
    clause: [[`结论如下。\n- ${p}。\n其余照旧。`, "结论如下。\n其余照旧。"], [`结论如下。${p}。其余照旧。`, "结论如下。其余照旧。"],
             [`结论如下，${p}。其余照旧。`, "结论如下。其余照旧。"]],
  }[kind]
  // 紧贴字词:以标点开头的只看后面、以冒号收尾的只看前面,分句前后各单贴一边、两边都贴各试一次
  const glue = {bracket: [], lead: [["结论如下", "了。"]], colon: [["如果", "其余照旧。"]],
                clause: [["如果", "了。"], ["如果", "。其余照旧。"], ["结论如下。", "了。"]]}[kind]
  for (const [text, want] of cases) {
    const r = cleanAnswer(text)
    out.push({piece, kind, text, want, got: r.text, reverted: Boolean(r.reverted)})
  }
  // 紧贴字词的只核对本身不含别的原话的(含的那些里,别的原话自成一句时照常去掉,见 test_writing_requirements_…)
  if (!filled.some(q => q !== p && p.includes(q))) for (const [before, after] of glue) {
    const glued = before + p + after, r = cleanAnswer(glued)
    out.push({piece, kind, glued: true, text: glued, scrubbed: scrubNotes(glued), got: r.text, reverted: Boolean(r.reverted)})
  }
}
console.log(JSON.stringify(out))
"""


def test_each_piece_copied_as_a_whole_clause_is_removed(tmp_path):
    """每条原话(含切出的分句)单独成行、句中、逗号之后照抄都去掉;原话里的数字不触发原样交付。"""
    out = [c for c in _node(tmp_path, _PIECE_CASES, None) if not c.get("glued")]
    assert len(out) > 300
    bad = [c for c in out if c["got"] != c["want"] or c["reverted"]]
    assert not bad, bad[:5]


def test_a_piece_glued_to_other_words_is_not_cut(tmp_path):
    """紧贴在别的字词上的不是照抄的原话,一字不动、不截半句(独立复审:「如果前面的数据够下结论就不用为它申请白名单条目了。」
    被截成「如果白名单条目了。」)。"""
    out = [c for c in _node(tmp_path, _PIECE_CASES, None) if c.get("glued")]
    assert len(out) > 300
    bad = [c for c in out if c["scrubbed"] != c["text"] or c["reverted"]]      # 用词替换(素材→本次排查)不归这一步管
    assert not bad, bad[:5]
    texts = ["如果前面的数据够下结论就不用为它申请白名单条目了。", "前面的数据够下结论就不用为它申请白名单条目了。",
             "本次采证已结束后，再补一次读数。", "如果取证时间已到就先收尾。",
             "请据此写主要来源，并用这组对比排除其余方向的依据。", "我们只列了前几行的不相加当合计吗？"]
    out = _clean(tmp_path, texts)
    assert [c["text"] for c in out] == texts and all(c["changed"] == [] for c in out)
    # (v1.7.2 rc9 二轮)「素材」这个词另由用词替换换掉(answer-tone.js WORD_RULES),紧贴的原话本身照旧不截
    glued = _clean(tmp_path, ["这份素材没有列出的规范、手册、案例，不写编号或出处的话也没关系。"])[0]
    assert glued["text"] == "这份排查结果没有列出的规范、手册、案例，不写编号或出处的话也没关系。"


_WRITER_CONSTANTS = r"""
import fs from "node:fs"
const {cleanAnswer} = await import(process.argv[2])
const texts = JSON.parse(fs.readFileSync(0, "utf8"))
console.log(JSON.stringify(texts.map(text => {
  const r = cleanAnswer("结论如下。\n" + text + "\n其余照旧。")
  return {text, got: r.text, reverted: Boolean(r.reverted)}
})))
"""


def test_writer_constants_copied_whole_leave_no_piece(tmp_path):
    """每个含原话的源码常量照抄进正文(占位符随便填):原话一段不留,也不原样交付。"""
    entries = _notes(tmp_path)["sources"]
    plugins = _plugin_constants(tmp_path)
    constants = sorted({_filled(s, " 甲乙 ") for name, es in entries.items()
                        for s in ({plugins[name]} if name in _PLUGIN_SOURCES else _sentences(name)) if any(e in s for e in es)})
    assert len(constants) > 100
    segments = {seg for es in entries.values() for e in es for seg in _segments(e)}
    out = _node(tmp_path, _WRITER_CONSTANTS, constants)
    bad = [c for c in out if c["reverted"] or any(seg in c["got"] for seg in segments)]
    assert not bad, bad[:5]


def _constant(path, name):
    tree = ast.parse((_COMMON / path).read_text(encoding="utf-8"))
    return next(ast.literal_eval(node.value) for node in tree.body
                if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == name for t in node.targets))


def test_direction_rule_with_the_session_clause_copied_whole_is_removed(tmp_path):
    """回退要求接上结束会话那半句(action_defaults.direction_rule(True),v1.7.7 r15:运行时拼出,源码里没有整条)照抄进正文:
    两段都去掉,前面的正文留着。"""
    rule, session = (_constant("evidence/action_defaults.py", n) for n in ("DIRECTION_RULE", "DIRECTION_SESSION"))
    joined = rule[:-1] + "；" + session
    got = [c["text"] for c in _clean(tmp_path, ["由 DBA 经审批后人工执行结束会话。\n" + joined, rule])]
    assert got[0].strip() == "由 DBA 经审批后人工执行结束会话。", got
    assert "每一步都写回退" not in got[1] and "统计信息" not in got[1], got


def test_cross_object_retry_text_keeps_only_the_fact(tmp_path):
    """跨对象退回的两种后半句(grounding.CROSS_CONDITION / CROSS_CONTEXT,v1.7.2 rc9):照抄进正文时去掉写给提交者的那半,
    前半「条件引用了另一个对象的记录」与对象名留着;只是说到「别的对象的读数」的正常句子不动。"""
    wording = {}
    for line in (_COMMON / "evidence/grounding.py").read_text(encoding="utf-8").splitlines():
        found = re.match(r'(CROSS_CONDITION|CROSS_CONTEXT) = "([^"]+)"', line)
        if found:
            wording[found.group(1)] = found.group(2)
    assert set(wording) == {"CROSS_CONDITION", "CROSS_CONTEXT"}
    head = "要确认还差：条件引用了另一个对象的记录（对象是 app-b）"
    copied = ["%s：%s。" % (head, wording[k]) for k in ("CROSS_CONDITION", "CROSS_CONTEXT")]
    normal = ["别的对象的读数放在附表里，与根因无关的去掉了。"]
    got = [c["text"] for c in _clean(tmp_path, copied + normal)]
    for text in got[:2]:
        assert "条件引用了另一个对象的记录" in text and "app-b" in text
        assert "evidence_ids" not in text and "确证条件" not in text and "根因文字点到" not in text
    assert got[2:] == normal


def test_writer_notes_copied_into_the_answer_are_removed_and_facts_stay(tmp_path):
    _pairs(tmp_path, [pair for _name, _template, samples in WRITER_NOTES for pair in samples])
    facts = [sample for _name, _template, sample in FACT_NOTES]
    out = _clean(tmp_path, facts)
    assert [c["text"] for c in out] == facts
    assert all(c["changed"] == [] for c in out)


def test_writing_requirements_copied_into_the_answer_read_cleanly(tmp_path):
    """写作要求、检索提示、退回说明照抄进正文的几种样子:整条、只抄几句、夹在正文里;事实部分留着、数字不触发原样交付。"""
    _pairs(tmp_path, [
        ("**结论**\n\n主要是会话 77 的长事务挡住了回收。\n\n### 写作要求（不要照抄本素材）\n"
         "- 骨架：`**潜在根因**` 独占一行作小标题，开头一句交代确定程度；再按可能性每个潜在根因写成一条顶层编号条目"
         "（1. 2. 3.，最多 3 条），条目里用连贯的话点名对象、讲清实测依据和还差哪项证据，不拆成「实测依据：」「还差：」"
         "「配置依据：」这类标签子项。块后另起一行接独占一行的小标题（**止血（P0）** / **处置建议（P1）** / **处置方向** / "
         "**下一步**），「可能是 / 疑似」只许出现在潜在根因块里。\n- 处置：本次通过的处置优先级为 P0、P1，用 **止血（P0）** / "
         "**处置建议（P1）** 写，说明针对哪一个潜在根因、做完看什么既能验证效果也能顺带确认或排除这个原因；审批、执行人和风险只用上面有依据的要素。\n\n"
         "**下一步**\n\n补取锁等待明细。",
         "**结论**\n\n主要是会话 77 的长事务挡住了回收。\n\n\n**下一步**\n\n补取锁等待明细。"),
        ("会话 77 持锁 95 秒。有据：读数带上素材里的时刻，不同时刻的读数不拼进一句；只列了前几行的不相加当合计。",
         "会话 77 持锁 95 秒。"),
        ("### 潜在根因（按可能性排序，最多 3 个；白名单脚本取到的证据还不足以确证）\n1. 长事务挡住回收。",
         "### 潜在根因\n1. 长事务挡住回收。"),
        ("视图 pg_locks：条目 #12 可读，用它执行（run --id 12；记证据用 record 的写法）。",
         "视图 pg_locks：条目 #12 可读。"),
        ("白名单里没有能读 pg_locks 的可执行条目（下面的候选只是关键词相近，不能当作取到了这项数据）。"
         "这项数据会改变结论就 propose 提交申请（下面有申请写法）；否则基于现有证据作答。",
         "白名单里没有能读 pg_locks 的可执行条目。"),
        ("### 待解释的现象（同次会话采样的读数，取数时刻 2026-12-17 10:00:00；这是那一刻的会话构成，问题发作在此之前、"
         "已经回落的，只能写成此刻的状态，不能当成发作期的读数；写进现象描述，说明哪些已由根因解释、哪些还没有；不单独当根因）\n- 等待分布：锁 12 个",
         "### 待解释的现象（同次会话采样的读数，取数时刻 2026-12-17 10:00:00；这是那一刻的会话构成）\n- 等待分布：锁 12 个"),
        ("申请 P-20261217-abc123 的预检没通过（列不存在）：正文如实说明这条 SQL 预检没过、要按报错改好后重新申请，不要写成导入后就能判断。",
         "申请 P-20261217-abc123 的预检没通过（列不存在）。"),
        ("- 用户要你直接动手处理：先正面说明本助手只做只读诊断、不会代为执行任何改动，再写清由谁（DBA / 运维 / 应用方）、怎么做。\n"
         "本助手只做只读诊断、不会代为执行任何改动，结束会话要由 DBA 经审批后人工执行。",
         "本助手只做只读诊断、不会代为执行任何改动，结束会话要由 DBA 经审批后人工执行。"),
        ("建议未引用与所挂根因对应的实测记录：参数变更记录 E7 不在所挂根因的证据里，参数变更引起的问题先把它放进根因证据（见参数变更作根因的写法）。"
         "所以调参这条先不写。", "所以调参这条先不写。"),
        # 第八轮新登记的:读数口径里按语句归并的新开个数(中间的解读留着,正文正常写的「近 10 分钟还新开 14 个」不动)
        ("- 按语句归并的事务中空闲会话（2026-12-17 10:00:00 那一刻）：订单更新 近 10 分钟还新开 14 个；余额查询 近 10 分钟没有新开"
         "（最近一条也是 1.9 小时前开始）。分开下结论：还在新开的那类是眼下还在产生这类会话的来源，没有新开的是遗留的老会话，"
         "最老的那几条不一定是主要来源；新开个数是同一次取数里按事务开始时刻数的，只写「近 10 分钟还新开 N 个」或「没有新开」，不写成在增长。",
         "- 按语句归并的事务中空闲会话（2026-12-17 10:00:00 那一刻）：订单更新 近 10 分钟还新开 14 个；余额查询 近 10 分钟没有新开"
         "（最近一条也是 1.9 小时前开始）。还在新开的那类是眼下还在产生这类会话的来源，没有新开的是遗留的老会话，最老的那几条不一定是主要来源。"),
        ("订单更新那一类近 10 分钟还新开 14 个，余额查询那一类没有新开。只写「近 10 分钟还新开 N 个」或「没有新开」，不写成在增长。",
         "订单更新那一类近 10 分钟还新开 14 个，余额查询那一类没有新开。"),
        # 按现象挂的写作要点(playbook.py):怎么写的要求去掉,各类原因成立的条件、作用与代价留着;「（见 [E12]）」不留「（见 ）」
        ("- 参数现值：处置里提到 a_param、b_param 时写本次读到的当前值；本次没读到的写「当前值本次未核对」，不按经验写默认值。\n- 其余照旧。",
         "- 其余照旧。"),
        ("- 两类恢复冲突各自成立的条件：锁冲突要有持排他锁的回放操作落在被取消的查询正在读的表上。",
         "- 锁冲突要有持排他锁的回放操作落在被取消的查询正在读的表上。"),
        ("- 参数只说明有没有发生冲突的条件，分不出是快照冲突还是锁冲突；要分清得看按冲突类型拆开的库级冲突计数。"
         "本次有这份计数（见 [E12]），按各类的多少写哪一类为主，差得不多时照实写两类都有。",
         "- 参数只说明有没有发生冲突的条件，分不出是快照冲突还是锁冲突；要分清得看按冲突类型拆开的库级冲突计数。本次有这份计数。"),
        ("本次没有拿到这份计数：按上面两类各自的条件哪一类满足来排可能性，开头写更可能的那一类和依据（条件、时长、时刻对不对得上），"
         "只在特定操作那一刻才会发生的那一类不排在前面，除非时刻对得上；「还差」里写明缺的就是这份按冲突类型拆开的库级冲突计数。",
         "本次没有拿到这份计数。"),
        ("- 处置先应用侧：长报表拆小、分批跑。参数放最后，只写成请 DBA 评估取舍后人工执行，说明作用和代价，不写成改参数的建议："
         "a_param 为 on 时主库会为备库查询留着旧版本，代价是主库清理被推迟（-1 是一直等）。",
         "- 长报表拆小、分批跑。a_param 为 on 时主库会为备库查询留着旧版本，代价是主库清理被推迟（-1 是一直等）。"),
        # 潜在根因下还没有通过的处置(renderer.py 的 uncovered,v1.7.7 起要回退、复验):新说法留前半句事实;rc7 的旧说法照认(NOTE_RULES)
        ("- 会话 77 的长事务：还没有能确定的处置。回答里写处置方向（谁来做、做什么、代价、回退、复验）和不依赖确证的防复发做法，"
         "用「建议先……」「可以考虑……」的口气。", "- 会话 77 的长事务：还没有能确定的处置。"),
        ("- 会话 77 的长事务：本次没有通过的处置：按写作要求写处置方向（谁来做、做什么、代价）和不依赖确证的防复发做法，"
         "不写成已确定的处置。", "- 会话 77 的长事务：本次没有通过的处置。"),
        ("按写作要求写处置方向（谁来做、做什么、代价）和不依赖确证的防复发做法，不写成已确定的处置。若确认是它，由 DBA 结束会话。",
         "若确认是它，由 DBA 结束会话。"),
        # 环境指令(rc8 加了后半句):整句照抄去掉,正文里的环境句留着
        ("第一句话带出素材首项的实例与环境，可和结论合写；全文只交代这一次，后文不再写「本次核对的是……」。本次核对的是 coredb 库（GaussDB 505.2.1，主库）。",
         "本次核对的是 coredb 库（GaussDB 505.2.1，主库）。"),
        # 截止收尾的写作要求第 4 条(turn-closing.js CLOSING_RULES,rc8;第 15 轮 R2 改成素材里的风险、回退、复验照原句保留):
        # 整条成行、只抄后半句、只抄实测状态那句都去掉,写出来的处置方向留着
        ("**下一步**\n\n- 建议由 DBA 核对会话 77 所在事务的来源。\n- 下一步先写查证动作（例如「建议由 DBA 核对某对象的某项记录」），"
         "不写任何会改动数据库的语句或命令；可以再写附条件的处置方向（「若确认是……，由谁经审批后人工执行……」），不写成已确定的处置。"
         "素材下一步里写了风险、回退、复验的，照原句保留；素材没写的不自己编；不写 SQL。"
         "素材里已经实测到的状态，照读数直接写，不改写成「若确认」。\n- 若确认是会话 77 的长事务挡住回收，由 DBA 经审批后人工结束该会话。",
         "**下一步**\n\n- 建议由 DBA 核对会话 77 所在事务的来源。\n- 若确认是会话 77 的长事务挡住回收，由 DBA 经审批后人工结束该会话。"),
        ("建议由 DBA 核对会话 77 所在事务的来源，可以再写附条件的处置方向（「若确认是……，由谁经审批后人工执行……」），"
         "不写成已确定的处置。素材下一步里写了风险、回退、复验的，照原句保留。若确认是长事务，由 DBA 经审批后人工结束会话 77。",
         "建议由 DBA 核对会话 77 所在事务的来源。若确认是长事务，由 DBA 经审批后人工结束会话 77。"),
        ("- 素材里已经实测到的状态，照读数直接写，不改写成「若确认」。\n- 本次已读到 ux_trade_no 不可用（indisusable 为否）。",
         "- 本次已读到 ux_trade_no 不可用（indisusable 为否）。"),
        # 白名单读数的写法(renderer.py WL_ROW_RULE,rc8;rc9 二轮改成列名紧挨着值):整条照抄去掉;正文里已写成的读数一字不动
        ("- 白名单读数后面括注的「整行」是取数结果原文，引用时把用到的列写成中文说法放进句子；列名不单独出现，要带时写成「中文说法 列名 为 值」，"
         "紧挨着值、不加括号，不照抄「列名=值」的写法。\n"
         "- 后端进程自己刷脏页 120 次（buffers_backend）、后台写进程 30 次（buffers_clean）。",
         "- 后端进程自己刷脏页 120 次（buffers_backend）、后台写进程 30 次（buffers_clean）。"),
        ("会话 77 的事务开始于 10:02:11（xact_start），连接来自 order-svc（application_name）。",
         "会话 77 的事务开始于 10:02:11（xact_start），连接来自 order-svc（application_name）。"),
        # 还不能确定但提交了申请(renderer.py INCONCLUSIVE_PROPOSAL_RULE):开头的事实留着
        ("- 判读确认后的授权、推进序列、启停触发器、重建索引这类处置照抄「若……，由 DBA 经审批后人工执行：`语句`」，"
         "对象照申请区块或读数原样写，用户点名的模式、表、账号逐个写进语句、不写成占位，不写「人工补授」这类；结束会话、删除、DROP、TRUNCATE、REVOKE、调参只写方向。\n"
         "- 本问题提交了白名单申请：按申请区块的判读结果，各写一句附条件的处置方向（「若……，由……经审批后人工执行……」），"
         "写明由谁经审批后人工执行；其余不写具体语句，不写成已确定的处置。", "- 本问题提交了白名单申请。"),
        ("若确认缺少权限，由 DBA 经审批后人工执行：`GRANT SELECT ON s1.t_a TO app_r`。",              # 照句式写出的处置不动
         "若确认缺少权限，由 DBA 经审批后人工执行：`GRANT SELECT ON s1.t_a TO app_r`。"),
        ("视图 pg_locks 只有候选条目。前面的数据够下结论就不用为它申请，先看会话 77 的长事务。",      # 后面接着逗号:不留「。，」
         "视图 pg_locks 只有候选条目。先看会话 77 的长事务。"),
        ("### 旧案原文（保留供查证）\n- 旧案现场：写入阻塞\n\n### 提交者的补充说明（留供查证）\n- \"这一步要应用负责人配合。\"\n\n"
         "以下提交原文未作为写作依据。不要照写这些说法，其中的读数以上方实测为准。只引用上方实测、知识原文和有依据的建议。\n- \"写入排队\"",
         "### 旧案原文\n- 旧案现场：写入阻塞\n\n### 提交者的补充说明\n- \"这一步要应用负责人配合。\"\n\n"
         "以下提交原文未作为写作依据。\n- \"写入排队\""),                  # 小标题与交代来历的那句留着,下面的条目不变成上一节的
    ])


def test_per_run_comparison_copied_into_the_answer_keeps_the_sentence(tmp_path):
    """单次类指标的前后时段对比(readings.PER_RUN_LINE,v1.7.3 rc9)照抄进正文:只去掉条目编号,对比句、倍数和止点留着。"""
    line = ("- Top SQL（时段增量） 1234567 的 avg_ms：前一时段 1.2 ms（E7） → 后一时段 3.0 ms（E9），约 2.5 倍；"
            "分别止于 2030-01-01 11:00:00、2030-01-02 10:10:00。")
    (out,) = _clean(tmp_path, [line])
    assert out["text"] == line.replace("（E7）", "").replace("（E9）", "")
    assert not out["reverted"]
