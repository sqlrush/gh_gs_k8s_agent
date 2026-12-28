// 回答出口的口吻清理(v1.7.2):写作时漏进正文的内部痕迹在交付前确定性地去掉。原则是只删痕迹、不改事实。
//   · 台账编号(E12 这类):行首的「E12：」,括号里只有编号、或以编号开头 / 收尾的那一段,正文里点名的编号
//     (作主语时换成「读数」,其余直接去掉);
//   · 写作素材里证据行尾的台账字段(实测值= / 基线= / 贡献占比= / 采集时间= / 对象= / 目标对象=):同一行已经写过的值
//     直接去掉,其余改成短语(「实测 X」「数据库时间 T 采集」「涉及 X」);行首的「对象=」「影响=」,「（整行：」,
//     「此刻（检查于 T）」这几个素材标签改成自然说法;「对象 / 涉及」后面照抄的「datname=x」这类列=值写成「x 库」;
//   · 技能报告的规则编号、检查码、检查门槛与英文维度名(「属于 R4」「命中 `VACUUM_XMIN_BLOCKED`，阈值 0，存在即命中」
//     「Overview 概况」「active N、idle N、IIT N」)换成中文说法,见 answer-codes.js;
//   · 内部流程词:写作素材、首诊、判断提交 / 提交判断、证据门、四项确证条件、缩进子项、取证时间已到、
//     判断句里的「确证是 / 确证为 / 尚未确证 / 无法确证」(说成「确认」),处置字段的
//     「需要且待审批」「条件后备」,以及素材里写给写作者的括注和读数口径提示;
//   · 同一句环境说明(「本次核对的是……（版本……）。」)一字不差写了两遍的,后一句整句去掉;
//   · 写作素材、写作要求、校验退回、白名单检索与申请提示里写给模型的原话,照抄进正文的逐字去掉(answer-notes.js,
//     先于别的清理);只认完整的分句,紧贴在别的字词上的不动;
//   · 夹在中文里的个别英文名词(possibility 一类),只认词表里的;
//   · 红线要求的内网地址掩码(10. / 172.16–31. / 192.168. 开头,见 answer-address.js):正文、行内代码、网址、
//     申请区块、代码块、HTML 注释里的都掩,只有巡检状态行「<!-- inspect-status … -->」不动;申请区块或代码块里
//     掩过地址时,块前补一句「地址已隐去，请按实际填写」的提示(块里的 SQL / 配置照原样留着别的部分,只换地址)。
//     不掩的只有用户原话里的、本会话登录过的实例地址(AnswerTone 从 gaussdb-login 的输出里记下)。
// 口吻清理不动:申请区块「建议加入白名单的 SQL（申请编号 …）」整块、代码块、行内代码(只放了一个词表检查码的除外)、
//      HTML 注释、网址,以及用户原话里出现过的同名编号(E12、R4 那可能是对象名)。
// 清理前后的数字集合(编号本身与掩掉的地址段除外)必须一致,不一致就只交付掩过地址的原文:宁可不清理,不能改事实。
// 逐字去掉的原话里的数字(「最多 3 个」「P0/P1」)与「阈值 0（存在即命中）」的门槛 0 不是事实,核对以去掉之后的为准。
// 只清理交给用户的正文:子代理会话、上下文压缩摘要一律不动。
// 巡检会话(v1.7.8 起)做保守版清理(cleanInspectAnswer):巡检写作要求正文带编号,「（E12）」「[E12]」这类引用照留,
//   台账编号一步只把证据门退回原话里以编号作主语的写法(「E49 的对象是实例」「条件引用了另一个对象的记录（…）」)
//   改成给用户的说法;其余各步照跑,另加巡检收尾的几处内部说法(「采证已收口」「按潜在根因收口」「已用完修正机会」);
//   不补人工执行那句(巡检正文的结构由巡检写作要求定)。inspect-turn.js 换上的正文(补注释、兜底正文)也走这一个函数。
// 诊断正文清理之后:回答给了处置(处置方向 / 处置建议 / 止血 / 根治小标题)却没交代人工执行的,在那一节末尾补一句
// (ensureManual,v1.7.2 rc9)。
//
// 不依赖 npm 包;本文件不是入口插件(由 tool-scope.js 引入),导出的不是插件函数。

import { addressesIn, loginAddresses, maskAddresses, mayLogIn } from "./answer-address.js"
import { bareCode, codeRules, DIMENSION_RULES, RULE_RE, THRESHOLD_RULES } from "./answer-codes.js"
import { scrubNotes } from "./answer-notes.js"

const MAX_CHARS = 200_000
const SKIP_AGENTS = new Set(["gsdb-worker", "compaction"])
const INSPECT_AGENT = "inspector"

// ---------------------------------------------------------------- 台账编号

// 编号:E + 1~4 位数字。前后不能紧挨字母数字(LSN、十六进制、科学计数、型号里的 E 都不算),也不接在路径的「/」后面
// (「E10/E13」这种编号之间的斜杠除外);用户原话里出现的不当编号。
const ID = String.raw`(?<![0-9A-Za-z_.#])(?<![A-Za-z]-)(?<!(?<!E\d{1,4})\/)E\d{1,4}(?![0-9A-Za-z_])(?![.\-]\d)`
const SEP = String.raw`[ \t]*(?:[、，,/~～–—-]|和|及|与|至|到)[ \t]*`
const IDS = `${ID}(?:${SEP}${ID})*`
const BOLD_IDS = String.raw`(?:\*\*)?(${IDS})(?:\*\*)?`
const CITE = String.raw`(?:参见|见|依据|证据|据)?[ \t]*`
// 分句起点:行首(可带列表标记)或句读 / 左括号 / 表格竖线之后
const CLAUSE = String.raw`(^[ \t]*(?:(?:[-*+]|\d{1,3}[.、)）])[ \t]+)?|[，,。；;：:（(|][ \t]*)`
const SUBJECT_VERBS = "显示|表明|说明|提示|指出|反映|是|为|里|中|按|记录|给出|可见|也|还|同样|则"

// 方括号里的编号(写作要点里「见 [E4]、[E9]」的写法)
const BRACKETED = String.raw`\[${ID}\](?:${SEP}\[${ID}\])*(?![(\[])`

const ID_RE = new RegExp(ID, "gu")
const ID_RULES = [
  // 「（见 [E14]）」整个括注、「见 [E4]、[E9]」整段去掉,不留「（见 ）」「见 」
  [new RegExp(String.raw`[ \t]*[（(][ \t]*${CITE}(${BRACKETED})[ \t]*[）)]`, "gu"), () => ""],
  [new RegExp(String.raw`[ \t]*(?:参见|见)[ \t]*(${BRACKETED})`, "gu"), () => ""],
  // [E12] 摘要(不是 markdown 链接)
  [new RegExp(String.raw`\[(${IDS})\](?!\()[ \t]*`, "gu"), () => ""],
  // 括号里只有编号:（E13、E14）（见 E21）
  [new RegExp(String.raw`[ \t]*[（(][ \t]*${CITE}(${IDS})[ \t]*[）)]`, "gu"), () => ""],
  // 以编号开头的括注:（E8–E12，白名单条目 #601 实测）→（白名单条目 #601 实测）
  [new RegExp(String.raw`([（(])[ \t]*${CITE}(${IDS})[ \t]*[，,；;][ \t]*`, "gu"), (_m, open) => open],
  // 分句里单独成段的编号:…，E23；… / …，E15）
  [new RegExp(String.raw`[ \t]*[，,；;][ \t]*${CITE}(${IDS})(?=[ \t]*[）)，,；;。])`, "gu"), () => ""],
  // 分句开头的标签:「- E27：…」「E20：…」「**E3**：…」「按应用看，E6/E10：…」
  [new RegExp(String.raw`${CLAUSE}${BOLD_IDS}[ \t]*(?:：|:(?!\d))[ \t]*`, "gmu"), (_m, lead) => lead],
  // 分句开头编号带括注:「- E8（同一采样）：…」→「- 同一采样：…」「E7（白名单条目 #527 实测）显示…」→「白名单条目 #527 实测显示…」
  [new RegExp(String.raw`${CLAUSE}${BOLD_IDS}[ \t]*[（(]([^（）()\n]{1,60})[）)]`, "gmu"), unwrap],
  // 「E36 的 conflicts」→「conflicts」
  [new RegExp(String.raw`([ \t]*)(\*\*${IDS}\*\*|${IDS})[ \t]*的([ \t]*)`, "gu"), bareId],
  // 作主语的编号:「E151 显示…」→「读数显示…」
  [new RegExp(String.raw`${CLAUSE}${BOLD_IDS}[ \t]*(?=${SUBJECT_VERBS})`, "gmu"), (_m, lead) => lead + "读数"],
  // 其余点名的编号直接去掉:「按 E6 实测」「检查 E34，」「实测 E25、E24）」;后面接「里 / 中」时换成「读数」
  [new RegExp(String.raw`([ \t]*)(\*\*${IDS}\*\*|${IDS})([ \t]*)`, "gu"), bareId],
]

const ASCII_WORD = /[0-9A-Za-z_]/
const CJK_CHAR = /[\u3400-\u9fff]/u

// 「（白名单条目 #56，实测）」拆开后写成「白名单条目 #56 实测」,不留顿开的逗号
function unwrap(match, lead, _ids, note, offset, whole) {
  const inner = note.replace(/[ \t]*[，,、][ \t]*(实测)$/u, (_m, word, at) => (/[0-9A-Za-z_%]$/.test(note.slice(0, at)) ? " " : "") + word)
  const next = whole[offset + match.length] || ""
  const spaced = /[0-9A-Za-z_%]$/.test(inner) && (CJK_CHAR.test(next) || ASCII_WORD.test(next))
  return lead + inner + (spaced ? " " : "")
}

// 表格里整格只有编号时不动(去掉会让表格错列),挨着表格竖线时留一个空格;在行首或列表标记之后时留下原来的缩进与空格
const LINE_HEAD = /^[ \t]*(?:(?:[-*+]|\d{1,3}[.、)）])[ \t]*)?$/u
// 中英文之间原来有空格的(「与 E36 的 conflicts」)去掉编号后仍留一个
function bareId(match, before, _ids, after, offset, whole) {
  const prev = whole[offset - 1] || ""
  const next = whole[offset + match.length] || ""
  if (prev === "|" && next === "|") return match
  if (prev === "|" || next === "|") return " "
  if (LINE_HEAD.test(whole.slice(whole.lastIndexOf("\n", offset - 1) + 1, offset))) {
    return before + (/^[里中]/u.test(next) ? "读数" : "")
  }
  if (/^[里中]/u.test(next)) return (ASCII_WORD.test(prev) ? " " : "") + "读数"
  const ascii = [ASCII_WORD.test(prev), ASCII_WORD.test(next)]
  return (ascii[0] && ascii[1]) || ((ascii[0] || ascii[1]) && before && after) ? " " : ""
}

// 巡检正文(v1.7.8):写作要求是正文带编号,括注与方括号里的编号照留;只改证据门退回原话里以编号作主语的写法
// (agent/common/evidence/grounding.py 的跨对象退回,经潜在根因的「还差」进正文)
const INSPECT_ID_RULES = [
  [new RegExp(String.raw`条件引用了另一个对象的记录[ \t]*[（(][ \t]*(${ID})[ \t]*的对象是[ \t]*([^（）()\n]{1,60})[）)]`, "gu"),
    (_m, _id, what) => "与该对象直接对应的读数（现有读数的对象是" + what + "）"],
  [/条件引用了另一个对象的记录/gu, () => "与该对象直接对应的读数"],
  [new RegExp(String.raw`([ \t]*)(${ID})[ \t]*的对象是`, "gu"),
    (_m, space, _id, offset, whole) => (space && ASCII_WORD.test(whole[offset - 1] || "") ? " " : "") + "该读数的对象是"],
]

// keep:用户原话里出现过的编号,不当台账编号处理
function idRules(keep, rules = ID_RULES) {
  return rules.map(([re, fn]) => [re, (...args) => {
    const ids = String(args[0]).match(ID_RE) || []
    return ids.some(id => keep.has(id)) ? args[0] : fn(...args)
  }])
}

// ---------------------------------------------------------------- 台账字段

const DETAIL_KEY = /^(实测值|基线|贡献占比|采集时间(?:（([^（）\n]{1,12})）)?|目标对象|对象)=/u
const gap = value => /^[\x21-\x7e]/.test(value) ? " " : ""
const tailGap = value => /[\x21-\x7e]$/.test(value) ? " " : ""

function phrase({ key, label, value }) {
  if (key === "实测值") return "实测" + gap(value) + value
  if (key === "对象") return "涉及" + gap(value) + value
  if (key === "目标对象") return "针对" + gap(value) + value
  if (key.startsWith("采集时间")) return (label ? label + " " : "") + value + tailGap(value) + "采集"
  return key + gap(value) + value          // 基线、贡献占比
}

function closing(text, open) {
  let depth = 0
  for (let i = open; i < text.length; i++) {
    const ch = text[i]
    if (ch === "\n") return -1
    if (ch === "（") depth += 1
    if (ch === "）" && --depth === 0) return i
  }
  return -1
}

// 括注按顶层「，」切段;不以字段名开头的段算上一个值的延续(值里本来就有逗号)
function fields(inner) {
  const pieces = []
  let depth = 0, start = 0
  for (let i = 0; i < inner.length; i++) {
    if (inner[i] === "（") depth += 1
    if (inner[i] === "）") depth -= 1
    if (inner[i] === "，" && depth === 0) {
      pieces.push(inner.slice(start, i))
      start = i + 1
    }
  }
  pieces.push(inner.slice(start))
  const out = []
  for (const piece of pieces) {
    const m = DETAIL_KEY.exec(piece)
    if (m) out.push({ key: m[1], label: m[2] || "", value: piece.slice(m[0].length).trim() })
    else if (out.length) out[out.length - 1] = { ...out[out.length - 1], value: out[out.length - 1].value + "，" + piece }
    else return null
  }
  return out
}

const WORD = /[0-9A-Za-z_]/
function mentioned(rest, value) {
  if (!value) return true
  for (let i = rest.indexOf(value); i !== -1; i = rest.indexOf(value, i + 1)) {
    const before = rest[i - 1] || "", after = rest[i + value.length] || "", after2 = rest[i + value.length + 1] || ""
    const headOk = !WORD.test(value[0]) || !/[0-9A-Za-z_.]/.test(before)
    const tailOk = !WORD.test(value.at(-1)) || (!WORD.test(after) && !(after === "." && /\d/.test(after2)))
    if (headOk && tailOk) return true
  }
  return false
}

function detailAt(text, i) {
  const end = closing(text, i)
  const parts = end > 0 && DETAIL_KEY.test(text.slice(i + 1, end)) ? fields(text.slice(i + 1, end)) : null
  return parts ? { end, parts } : null
}

// 一行里去掉台账字段括注后的文字:判断「同一行写过」只看正文,不拿另一处字段括注作数(两处都去掉就丢了值)
function withoutDetails(line) {
  let out = "", pos = 0
  for (let i = line.indexOf("（"); i !== -1; i = line.indexOf("（", i + 1)) {
    const found = i >= pos && detailAt(line, i)
    if (!found) continue
    out += line.slice(pos, i) + " "
    pos = found.end + 1
    i = found.end
  }
  return out + line.slice(pos)
}

// 「（实测值=0，采集时间（数据库时间）=T，对象=X）」:同一行写过的值去掉,其余改成短语;全去掉时括注整个不要
function ledgerDetails(text, expand) {
  let out = "", pos = 0
  for (let i = text.indexOf("（"); i !== -1; i = text.indexOf("（", i + 1)) {
    if (i < pos) continue
    const found = detailAt(text, i)
    if (!found) continue
    const { end, parts } = found
    const lineStart = text.lastIndexOf("\n", i) + 1
    const lineEnd = text.indexOf("\n", end) < 0 ? text.length : text.indexOf("\n", end)
    const rest = expand(withoutDetails(text.slice(lineStart, i)) + " " + withoutDetails(text.slice(end + 1, lineEnd)))
    const kept = parts.filter(part => !mentioned(rest, expand(part.value))).map(phrase)
    let start = i
    if (!kept.length) while (start > pos && (text[start - 1] === " " || text[start - 1] === "\t")) start -= 1
    out += text.slice(pos, start) + (kept.length ? "（" + kept.join("，") + "）" : "")
    pos = end + 1
    i = end
  }
  return out + text.slice(pos)
}

// 「对象 / 涉及」后面照抄台账的「列=值」(「这颗计数的对象 datname=x」,v1.7.3):认得的列换成中文说法、
// 认不得的列去掉(值里有数字的留着,不然数字集合对不上、整段清理作废);一列也认不得时不动。
// 与素材那边(evidence/degraded.py 的 PAIR_LABELS)同一张表
const PAIR_WORDS = { datname: v => v + " 库", usename: v => "用户 " + v, rolname: v => "用户 " + v,
  application_name: v => "应用 " + v, relname: v => "表 " + v, pid: v => "会话 " + v, sessionid: v => "会话 " + v,
  slot_name: v => "复制槽 " + v }
const PAIR = String.raw`[a-z_]+[ \t]*=[ \t]*[^\s，,；;。、（）()=]+`
const OBJECT_PAIRS = new RegExp(String.raw`(?<=(?:对象|涉及)[ \t]*[=:：]?[ \t]*)(${PAIR}(?:[，,][ \t]*${PAIR})*)(?:[ \t]+(?=\p{Script=Han}))?`, "gu")
function pairWords(match, run) {
  const pairs = run.split(/[，,]/u).map(p => p.split("=").map(x => x.trim()))
  if (!pairs.some(([k, v]) => PAIR_WORDS[k] && v)) return match
  const kept = pairs.filter(([k, v]) => PAIR_WORDS[k] || /\d/u.test(v))
  return [...new Set(kept.map(([k, v]) => PAIR_WORDS[k] ? PAIR_WORDS[k](v) : k + "=" + v))].join("、")
}

const LABEL_RULES = [
  [/（整行：(?=[^（）\n]*=)/gu, () => "（同一行读数："],
  [OBJECT_PAIRS, pairWords],
  [/此刻（检查于 ?(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?)）/gu, (_m, at) => at + " 检查时"],
  [/此刻（检查时刻未给出）/gu, () => "此刻"],
  [/^([ \t]*(?:[-*+][ \t]+)?)对象=(\S)/gmu, (_m, lead, ch) => lead + "涉及" + gap(ch) + ch],
  [/^([ \t]*(?:[-*+][ \t]+)?)影响=(?=\S)/gmu, (_m, lead) => lead + "影响："],
]

// ---------------------------------------------------------------- 内部流程词与写给写作者的话

// 写在句中、要去掉的半句只认完整的分句:前面不能紧贴字词(行首、空白、标点才行),后面也不能(「如果……了」里的不动)
const FREE = String.raw`(?<![\p{L}\p{N}_])`
const ENDS = String.raw`(?![\p{L}\p{N}_])`

// 素材里写给写作者、要换个说法或带变体的原话(逐字):readings.py 的读数口径与知识库出处,renderer.py / grounding.py /
// wl_proposals.py 的几处括注与退回说明。其余逐字照删的原话(写作要求、校验退回、白名单检索与申请的提示)在
// answer-notes.js,那边先跑。这些句子由 docker/tests/test_answer_tone_notes_units.py 与源码逐字核对,那边改了措辞要同步这里
const NOTE_RULES = [
  [/（含推断\/估算值，正文引用该数值或结论时须写明「推断」或「估算」）/gu, () => "（含推断/估算值）"],
  [/（请写入正文并讲清与基线\/预期的对比及因果关系）|（不要照抄本素材）|（正文如实说明）/gu, () => ""],
  [/（在正文末尾原样附上，不改编号、SQL 与登记语句）/gu, () => ""],
  [/^[ \t]*回答末尾照抄下面这一节（不要改写编号）：[ \t]*\n?/gmu, () => ""],
  [new RegExp(String.raw`${FREE}(?:本轮)?采证已结束(?:[。，,]|${ENDS})[ \t]*(?:请根据本次诊断回包直接向用户作答。?)?[ \t]*`, "gu"), () => ""],
  [new RegExp(String.raw`${FREE}(?:本轮|本次)?取证时间已到(?:[，,][ \t]*正在收尾)?(?:[，,][ \t]*不再调用工具)?(?:[，,。；;]|${ENDS})[ \t]*`, "gu"),
    () => ""],
  // 素材「读数与出处的口径」一节写给写作者的话(agent/common/evidence/readings.py;累计计数的注记是事实,不删)
  [new RegExp(String.raw`(?:[。；;][ \t]*|${FREE})各写各的时刻，不拼成一句，也不写成时段${ENDS}`, "gu"), () => ""],
  [new RegExp(String.raw`：有对应上限读数的对照着写，没有的写成「(?:很)?可能触到了上限」，并说明还差哪项上限读数${ENDS}`, "gu"), () => ""],
  [new RegExp(String.raw`(?:([；;])[ \t]*|${FREE})不要把列出的几行相加当合计，要总数就用结果里的合计或其他检查给出的总数${ENDS}[。；;]?`, "gu"),
    (_m, lead) => lead ? "。" : ""],
  [new RegExp(String.raw`${FREE}素材(?:里|中)?(?:只|仅)列(?:出)?了?其中`, "gu"), () => "只列出了其中"],
  // 「只列了前几行、不相加当合计」被改写成括注或半句照搬(v1.7.2 rc9,「整表共 7 行（若看合计以查询汇总为准，列出的行不相加）」):
  // 只去掉含「不相加 / 相加当合计 / 汇总为准」的括注,以及「列出的几行不相加」这类半句;前面的行数是事实,留着
  [/[ \t]*[（(][^（）()\n]{0,60}?(?:不相加|相加当合计|汇总为准)[^（）()\n]{0,30}?[）)]/gu, () => ""],
  [/[，,；;][ \t]*[^，,。；;\n（）()]{0,20}?(?:列出的(?:前?几)?行|这几行)不(?:要|能)?相加(?:当合计)?(?=[。；;，,\n]|$)/gu, () => ""],
  [new RegExp(String.raw`[ \t]*${FREE}正文写「白名单条目 #编号 取到」只能用这几个编号，其余读数按出自哪项检查（[^（）\n]{0,30}）写[。；;]?`, "gu"), () => ""],
  [new RegExp(String.raw`：正文不要把任何读数写成出自某个白名单条目${ENDS}`, "gu"), () => ""],
  [new RegExp(String.raw`(?:[，,；;][ \t]*|${FREE})据此写主要来源，并用这组对比排除其余方向${ENDS}`, "gu"), () => ""],
  // 已确证时的分项对比尾巴(readings.py CONFIRMED_NOTE,rc8 起带运行时填的照抄句):整段或只抄后半句,都只留前面的
  // 「X 远多于其余各项」;正文自己写的「确认是 X」「b=3、c=0 可以排除」(不带「照写」和引号)不动
  [new RegExp(String.raw`(?:[，,；;][ \t]*|${FREE})这组对比是已确证根因的依据[：:][ \t]*开头照写「确认是 [^」\n]{1,64}」，` +
    String.raw`排除时照写「[^」\n]{1,240}可以排除」${ENDS}`, "gu"), () => ""],
  [new RegExp(String.raw`(?:([，,；;：:])[ \t]*|${FREE})开头照写「确认是 [^」\n]{1,64}」，排除时照写「[^」\n]{1,240}可以排除」` +
    String.raw`${ENDS}([。；;]?)`, "gu"), (_m, lead, end) => lead && end ? "。" : ""],
  [new RegExp(String.raw`[，,][ \t]*引用时把前后两次读数都写出来${ENDS}`, "gu"), () => ""],
  [new RegExp(String.raw`${FREE}正文不凭名字推断它做什么，也不认定它就是用户说的某个作业，`, "gu"), () => ""],
  [new RegExp(String.raw`：正文不写规范库、运维手册、历史案例的编号或出处${ENDS}`, "gu"), () => ""],
  // 知识库出处一行(readings.py 的 KB_LINE):整行照抄的去掉整行,句中照抄的整句或后半句去掉;上面一条是旧说法,照认
  [/^[ \t]*(?:[-*+][ \t]+)?知识库出处[：:][ \t]*正文只写本?素材里列出的知识库条目(?:[；;，,][ \t]*本?素材(?:里|中)?没有列出的规范、手册、案例，不写编号或出处)?[。；;]?[ \t]*(?:\n|$)/gmu,
    () => ""],
  [new RegExp(String.raw`(?:${FREE}知识库出处[：:][ \t]*|${FREE})正文只写本?素材里列出的知识库条目` +
    String.raw`(?:[；;，,][ \t]*本?素材(?:里|中)?没有列出的规范、手册、案例，不写编号或出处)?${ENDS}[。；;]?`, "gu"), () => ""],
  [new RegExp(String.raw`(?:([，,；;：:])[ \t]*|${FREE})本?素材(?:里|中)?没有列出的规范、手册、案例，不写编号或出处${ENDS}([。；;]?)`, "gu"),
    (_m, lead, end) => lead && end ? "。" : ""],
  // 领域写作要点(playbook.py 的 STANDBY_PARAMS):前后两段由 answer-notes.js 去掉;中间这半句跨了两个常量,在这里认
  [/^[ \t]*(?:[-*+][ \t]+)?本次没读到的写「当前值本次未核对」[。；;]?[ \t]*(?:\n|$)/gmu, () => ""],
  [new RegExp(String.raw`(?:([，,；;])[ \t]*|${FREE})本次没读到的写「当前值本次未核对」${ENDS}([。；;]?)`, "gu"),
    (_m, lead, end) => lead && end ? "。" : ""],
  [/读数与出处的口径（引用时照这里写）|读数口径（引用这些读数时照这里写）/gu, () => "读数说明"],
  [/^(#{1,6}[ \t]*)读数(?:与出处的)?口径[ \t]*$/gmu, (_m, mark) => mark + "读数说明"],
  // 禁提项小标题(renderer.py):下面的条目还在,换成给用户也通顺的说法,不整行去掉
  [/^([ \t]*(?:#{1,6}[ \t]*)?)正文禁提的无关、未采用或已排除项(?=[ \t]*$)/gmu, (_m, mark) => mark + "与本次问题无关、未采用或已排除的项"],
  // 素材小标题里写给写作者的括注(renderer.py / knowledge.py / relayed_facts.py / brief_prose.py)
  [/[ \t]*（只说明升级路径，正文写成「若……，再由……」）/gu, () => ""],
  [/（紧跟止血写成「若……，再由……」；/gu, () => "（"],
  [new RegExp(String.raw`${FREE}要说成已确认还差的实测（用自己的话讲）：`, "gu"), () => "要确认还差这些实测："],
  [/（提交者转述，/gu, () => "（"],
  [/[ \t]*（提交者转述）/gu, () => ""],              // v1.7.8 起小标题不再带「没有逐条核对」
  // 写作要求「第一句话交代实例和环境」被说给了用户:「先交代核对的是哪个实例和环境：本次核对的是……」只留后面的环境句
  [new RegExp(String.raw`${FREE}先交代(?:一下)?(?:本次)?核对的是?哪个实例(?:和|与|及)环境[：:][ \t]*`, "gu"), () => ""],
  [/[ \t]*（提交者）/gu, () => ""],
  // 素材里没有通过的处置(renderer.py 的 uncovered,rc7 的旧说法;rc8 起由 answer-notes.js 认新说法):照抄时只留「本次没有通过的处置」
  [new RegExp(String.raw`[：:][ \t]*按写作要求写处置方向（谁来做、做什么、代价）和不依赖确证的防复发做法[，,][ \t]*不写成已确定的处置${ENDS}`, "gu"),
    () => ""],
  [new RegExp(String.raw`${FREE}按写作要求写处置方向（谁来做、做什么、代价）和不依赖确证的防复发做法[，,][ \t]*不写成已确定的处置${ENDS}[。；;]?`, "gu"),
    () => ""],
  // 潜在根因「还差」里的退回说明(grounding.py 的 proof_errors,经 renderer.confirm_gaps 进素材):只留缺什么
  [/[ \t]*（或?白名单同一行按原因分项的计数里[^（）\n]{0,200}?另配一条时间吻合的其他实测）/gu, () => ""],
  [new RegExp(String.raw`[：:][ \t]*确证条件只引用与根因同一对象的读数[，,][ \t]*别的对象的读数放进[ \t]*evidence_ids${ENDS}`, "gu"), () => ""],
  [new RegExp(String.raw`[；;][ \t]*存在性、时段、量级和因果链请引用现象本身的实测记录${ENDS}`, "gu"), () => ""],
]

const CHECKED = "(?:核对|确认|校验|核实|检查|验证)"
const CONDITION = "(?:存在性|时间吻合|时段吻合|量级贡献|量级解释得了|量级|因果闭环|因果链)"
const CONDITIONS = String.raw`${CONDITION}(?:[ \t]*(?:[、，,/]|和|与|及)[ \t]*${CONDITION}){2,}`
const APPROVAL = { "需要且待审批": "执行前要经审批", "需要且已取得": "已取得这一步的审批", "已被驳回": "审批已被驳回，不能执行" }
const WORD_RULES = [
  [/写作素材/gu, () => "排查结果"],
  // 首诊(第一轮排查的内部叫法):「首诊快照区间」「本次首诊 Dead Tuples 检查」「首诊时」
  [/首诊(?:的)?(?=[ \t]*快照区间)[ \t]*/gu, () => "初步排查时的"],
  [/首诊([ \t]*)(?=([A-Za-z])|检查)/gu, (_m, _sp, ascii) => "初步排查中的" + (ascii ? " " : "")],
  [/首诊/gu, () => "初步排查"],
  [/(本次|本轮|这次|这轮)(?:的)?素材(?![库表包])/gu, (_m, when) => when + "排查"],
  // 「判断提交还是回滚」这类正常说法不动
  [/(?<!事务|应用|代码|程序|是否|用于|需要|无法|能否|自行|如何|怎么|来|去|再|先|要)判断提交(?![ \t]*(?:还是|或|与否|是否|成功|失败|的时机|与回滚|和回滚|\/))(?=(之?前|以前)?)/gu,
    (_m, before) => before ? "给出诊断结论" : "诊断结论"],
  [/(?<=已|已经|先|再|并|才|需|需要|要|未|没|没有|还没|还没有|尚未|正在|一并|单独|分别|各自|等|待|后)提交判断(?!逻辑|条件|规则|标准|依据)/gu,
    () => "给出诊断结论"],
  [new RegExp(`(?:未|没有?|尚未|还没有?)(?:通过|过|经过|经)?证据门(?:的)?${CHECKED}?`, "gu"), () => "未经核实"],
  [new RegExp(`证据门(?:已经?|都已)${CHECKED}(?:过)?`, "gu"), () => "已核实"],
  [new RegExp(`(已经?)?(?:通过|过了|经过|经)证据门(?:的)?${CHECKED}?`, "gu"), (_m, done) => done ? "已核实" : "经核实"],
  [new RegExp(`证据门(?:的)?${CHECKED}`, "gu"), () => "证据核对"],
  [/证据门/gu, () => "证据核对"],
  // 确证四条件的内部名目:「补齐存在性、时间吻合、量级贡献和因果闭环四项确证条件」→「补齐确证根因所需的证据」
  [new RegExp(String.raw`(确证所需的|确证的|确证)?这?(?:四项|四个|四)?(?:确证)?条件[ \t]*[（(][ \t]*${CONDITIONS}[ \t]*[）)]`, "gu"),
    (_m, lead) => lead ? "确证所需的证据" : "确证根因所需的证据"],
  [new RegExp(String.raw`${CONDITIONS}[ \t]*这?(?:四项|四个|四)?(?:确证)?条件`, "gu"), () => "确证根因所需的证据"],
  [/四项确证条件|确证四条件/gu, () => "确证条件"],
  // 「确证」是证据核对的内部说法(v1.7.3):正文里判断句「（已）确证是 / 确证为」与否定「尚未 / 无法 / 未能确证」
  // 统一说成「确认」;「足以确证根因」「确证所需的证据」这类不是判断句的不动
  [/确证(?=是|为)/gu, () => "确认"],
  [/(尚未|无法|未能)确证/gu, (_m, neg) => neg + "确认"],
  [/缩进的?子项[：:][ \t]*/gu, () => ""],
  [/(?<=^|[\s，,。；;：:（(在从据按])素材(?=中|里)/gmu, () => "本次排查"],     // 「媒体素材中」这类业务词不动
  // 紧贴在中文后面、接着说「没有 / 未」的(v1.7.2 rc9,「具体阈值素材中没有」):业务里的「媒体素材中没有」这类不动
  [/(?<=[\u3400-\u9fff])(?<!媒体|图片|视频|广告|营销|设计|宣传|课程|教学|文案)素材(?:中|里)(?=没有|没|未)/gu, () => "本次排查中"],
  // 审批配对的写作要求被改写后照搬(v1.7.2 rc9,「三者的审批只适用于各自的动作、执行人和目标。」):整句去掉
  [/(?<=^|[。！？!?；;])[ \t]*[^。！？!?；;\n]*审批只适用于[^。！？!?；;\n]*[。！？!?；;]?/gmu, () => ""],
  // 「需人工执行」被塞在动词前面当修饰(v1.7.2 rc9,「经审批、需人工执行地取消」):改成「经审批后人工取消」
  [/经审批[、，,]?[ \t]*需人工执行地/gu, () => "经审批后人工"],
  [/需人工执行地/gu, () => "人工"],
  // 其余各种写法里的「素材」(v1.7.2 rc9 二轮,「素材的进一步核对里提到」「而且素材记录显示」):前面几条没认到的一律换成
  // 「本次排查」。媒体、图片这类业务里的「素材」和「素材库 / 素材表」不动(行内代码、代码块本来就不动)
  [/(这份|那份|该份|该)素材(?![库表包])/gu, (_m, which) => which + "排查结果"],
  [/(?<!媒体|图片|视频|音频|图文|广告|营销|设计|宣传|课程|教学|文案|直播|美术)素材(?![库表包])/gu, () => "本次排查"],
  // 处置字段的审批状态与条件后备(agent/common/evidence/schema.py 的取值;说法与 brief_prose.py 的 APPROVAL_TEXT 一致)
  [/审批状态[ \t]*(?:为|是|：|:|=)?[ \t]*不需要(?:审批)?/gu, () => "不需要审批"],
  [/(?:审批状态|审批)[ \t]*(?:为|是|：|:|=)?[ \t]*(需要且待审批|需要且已取得|已被驳回)/gu, (_m, state) => APPROVAL[state]],
  [/需要且待审批/gu, () => APPROVAL["需要且待审批"]],
  [/审批[ \t]*[=＝][ \t]*(?=执行前要经审批|已取得这一步的审批|不需要审批|审批已被驳回)/gu, () => ""],
  [/需要且已取得(?:审批)?/gu, () => APPROVAL["需要且已取得"]],
  [/条件后备(?:候选)?(?=由)/gu, () => "备选做法是"],
  [/条件后备(?:候选)?/gu, () => "备选做法"],
]

// 巡检收尾的内部说法(v1.7.8;诊断脚本的收口回包与降级原因,巡检正文照抄进来):先于 WORD_RULES 跑,
// 「已用完证据门修正机会」整段换掉,不剩「证据核对修正机会」。数字一个不删(「最多 3 个」照留)。
// 只认这几种搭配:「在应用侧收口」「收口对应事务」「补采证据」是正常说法,不动
const INSPECT_WORD_RULES = [
  [/[ \t]*[（(][ \t]*已?用完(?:了)?(?:证据门)?(?:的)?修正机会[ \t]*[）)]/gu, () => ""],
  [/(?:已?用完(?:了)?(?:证据门)?(?:的)?修正机会|(?:证据门)?(?:的)?修正机会(?:已经?|都已)?用完(?:了)?)/gu, () => "核对次数已用完"],
  [/(?:证据门)?(?:的)?修正机会/gu, () => "核对机会"],
  [/采证已收口/gu, () => "取证已结束"],
  [/(按|作为)潜在根因((?:[ \t]*[（(][^（）()\n]{0,16}[）)])?)[ \t]*收口/gu,
    (_m, verb, note) => verb + "可能的原因" + note + "给出方向"],
  [/截止线收口/gu, () => "截止线停止取证"],
  [/收口(?=时)/gu, () => "收尾"],
  [/收口(?=统计|回执)/gu, () => ""],
  [/(?<!补)采证(?!据)/gu, () => "取证"],
]

// 夹在中文之间的英文名词(词表里的才换)
const CJK = String.raw`[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]`
const ENGLISH_RULES = [
  [new RegExp(String.raw`(?<=${CJK})[ \t]*(?:possib(?:ility|lity|ilty|ilities|lities)|likelihood|probability)[ \t]*(?=${CJK})`, "giu"),
    () => "可能性"],
]

// ---------------------------------------------------------------- 不动的区域

const HEADING = /建议加入白名单的\s*SQL\s*[（(]\s*申请编号\s*P-\d{8}-[0-9a-f]{6}\s*[）)]/gu
// 与 common/evidence/wl_answer.py 的 _BLOCK_END 一致:下一个标题,或独占一行的加粗小标题(区块自己的三个小标题除外)
const BLOCK_END = /^(?:#{1,6}\s|\*\*(?!为什么需要|SQL|登记语句)[^*\n]{1,20}\*\*[ \t]*$)/gmu
const CODE_BLOCKS = [
  /^[ \t]*(`{3,}|~{3,})[^\n]*\n[\s\S]*?^[ \t]*\1[ \t]*$/gmu,   // 代码块
  /^[ \t]*(?:`{3,}|~{3,})[^\n]*\n[\s\S]*$/gmu,                    // 没收口的代码块:到文末
  /<!--[\s\S]*?-->/gu,                                              // HTML 注释(巡检状态行、模板标记)
]
const LINKS = /https?:\/\/[^\s<>()（）[\]]+/gu                     // 网址
const INLINE_CODE = /``[^\n]*?``|`[^`\n]+`/gu
const PROTECT = [...CODE_BLOCKS, INLINE_CODE, LINKS]               // 口吻清理另外不动行内代码
// 地址掩码只让开巡检状态行(inspect-turn.js 写的「<!-- inspect-status {…} -->」,要与 status.json 逐字一致),
// 别的 HTML 注释照掩;申请区块、代码块里的地址照掩,块前补一句提示
const STATUS_COMMENT = /<!--[ \t]*inspect-status\b[^\n]*?-->/gu
const FENCES = CODE_BLOCKS.slice(0, 2)
const ADDRESS_NOTE = "（下面这段里的内网地址已隐去，写成 x.x.x.N 的地方请按实际地址填写。）"
const SLOT = /\uE000([\uE010-\uE019]+)\uE001/gu
const HAS_SLOT = /\uE000/u
const slot = n => "\uE000" + [...String(n)].map(d => String.fromCharCode(0xE010 + Number(d))).join("") + "\uE001"
const slotIndex = code => Number([...code].map(c => c.charCodeAt(0) - 0xE010).join(""))

function blockSpans(text) {
  const spans = []
  for (const m of text.matchAll(HEADING)) {
    const start = text.lastIndexOf("\n", m.index) + 1
    if (spans.length && start < spans[spans.length - 1][1]) continue
    BLOCK_END.lastIndex = m.index + m[0].length
    const next = BLOCK_END.exec(text)
    spans.push([start, next ? next.index : text.length])
  }
  return spans
}

function replaceSpans(text, spans, fn) {
  let out = "", pos = 0
  for (const [start, end] of spans) {
    out += text.slice(pos, start) + fn(text.slice(start, end))
    pos = end
  }
  return out + text.slice(pos)
}

// 行内代码里只有一个数字或一个对象名(v1.7.7 P6):给用户的正文里不包反引号(例如「`82` 个」写成「82 个」)。
// 数字可带正负号、千分位、小数与一个单位;对象名是标识符,可带模式名 / 库名前缀(最多三段),得有小写字母。文件名、
// 编号(E12、R4)、全大写的常量名与关键字(检查码、SQL 关键字)、带空格 / 符号 / 括号的写法(命令、SQL、参数赋值、
// 函数调用、地址、版本号)照留反引号
const PLAIN_NUMBER = /^[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[ \t]?(?:%|[KMGTP]i?B|[KMGTP]|B|ms|s|min|h|毫秒|秒|分钟|小时|天|行|个|条|次|页|万|亿))?$/u
const PLAIN_NAME = /^[A-Za-z_][A-Za-z0-9_$]*(?:\.[A-Za-z_][A-Za-z0-9_$]*){0,2}$/u
const FILE_NAME = /\.(?:py|sh|js|mjs|ts|sql|ya?ml|json|md|log|txt|csv|conf|cfg|ini|xml|html?)$/iu
const HAS_LOWER = /[a-z]/u
export function plainValue(span) {
  const inner = /^`([^`\n]+)`$/u.exec(span)?.[1]
  if (inner === undefined) return ""
  if (PLAIN_NUMBER.test(inner)) return inner
  return PLAIN_NAME.test(inner) && HAS_LOWER.test(inner) && !FILE_NAME.test(inner) ? inner : ""
}

function mask(text, protect = PROTECT) {
  const saved = []
  const keep = piece => slot(saved.push(piece) - 1)
  let unwrapped = false
  // 只有一个数字 / 对象名的:去掉反引号,里面的字照旧保护起来,后面的口吻清理不动它
  const inline = piece => {
    const code = bareCode(piece)
    if (code) return code
    const value = plainValue(piece)
    if (!value) return keep(piece)
    unwrapped = true
    return keep(value)
  }
  let out = replaceSpans(text, blockSpans(text), keep)
  // 行内代码里只放了一个词表检查码的(`VACUUM_XMIN_BLOCKED`)去掉反引号,和正文里的一样换成规则名
  for (const re of protect) out = out.replace(re, piece => re === INLINE_CODE ? inline(piece) : keep(piece))
  return { text: out, saved, unwrapped }
}

function unmask(text, saved) {
  let out = text
  for (let round = 0; round < 8 && HAS_SLOT.test(out); round++) {
    out = out.replace(SLOT, (_m, code) => saved[slotIndex(code)] ?? "")
  }
  return out
}

// ---------------------------------------------------------------- 入口

/** 事实数字的集合:台账编号(E12)和规则编号(R4)本身不算。清理前后必须一致。 */
export function factNumbers(text) {
  const masked = String(text ?? "").replace(ID_RE, " ").replace(RULE_RE, " ")
  return [...new Set(masked.match(/\d+(?:\.\d+)?/g) || [])].sort()
}

/**
 * 只掩内网地址。巡检状态行不动;申请区块、代码块里的照掩,掩过的块前补一句提示;其余(正文、行内代码、网址、
 * 别的 HTML 注释)直接掩。
 * keep:不掩的地址(用户原话里的、本会话登录过的实例)。
 */
export function maskPrivateAddresses(text, keep = new Set()) {
  if (typeof text !== "string" || !text || text.length > MAX_CHARS) return text
  const saved = []
  const hold = piece => slot(saved.push(piece) - 1)
  let changed = false
  const block = piece => {
    const out = maskAddresses(piece, keep)
    if (out === piece) return hold(piece)
    changed = true
    return hold(ADDRESS_NOTE + "\n\n" + out)
  }
  let out = text.replace(STATUS_COMMENT, hold)
  out = replaceSpans(out, blockSpans(out), block)
  for (const re of FENCES) out = out.replace(re, block)
  const masked = maskAddresses(out, keep)
  return changed || masked !== out ? unmask(masked, saved) : text
}

/** 用户原话里出现的台账编号(E12)与规则编号(R4)(可能是对象名),清理时不当编号处理。 */
export function keptIds(question) {
  const text = String(question ?? "")
  return new Set([...(text.match(ID_RE) || []), ...(text.match(RULE_RE) || [])])
}

const sameSet = (a, b) => a.length === b.length && a.every((v, i) => v === b[i])

function applyRules(text, rules) {
  return rules.reduce((out, [re, fn]) => out.replace(re, fn), text)
}

// 劝阻句(v1.7.8):连接上限的劝阻写成假设句或光杆动词开头(「如果此时调大 max_connections，它不会消除……」
// 「调大连接上限不仅无法消除……」),先讲动作、后讲否定,读的人容易看成建议。按写作要求(renderer.py WORDING_RULE)
// 改成开头就否定、理由另起一句用「它」指代。只认连接上限这一类、后文紧跟否定理由的;正面说法(「就能放进更多会话」
// 「它不会再拒连」)、别的参数、已经写了「不要」的都不动
const CONN_KNOB = String.raw`(?:max_connections|最大连接数|连接数上限|连接上限)`
const RAISE_KNOB = String.raw`(?:调大|加大|放大|增大|提高|扩大|上调|调高)\s*[^，,。；;！？\n]{0,12}?${CONN_KNOB}[^，,。；;！？\n]{0,8}?`
const DOWNSIDE = String.raw`(?:也|并|都)?(?:不仅(?:无法|不能|不会)|并不能|不能|无法|不会(?!再)|解决不了|消除不了|只会|反而|没有?用|无济于事|于事无补|治标不治本)`
const RASH = "(?:贸然|盲目|直接|单纯|一味)?"
const DISSUADE_RULES = [
  [new RegExp(String.raw`(?:如果|若|假如|要是|倘若)(?:此时|现在|这时|当前)?${RASH}(${RAISE_KNOB})[ \t]*[，,][ \t]*(?=((?:它|这样做|这)?)${DOWNSIDE})`, "gu"),
    (_m, act, pronoun) => "不要" + act.replace(/\s+$/u, "") + "。" + (pronoun ? "" : "它")],
  [new RegExp(String.raw`(^|[。！？；;\n]|\*\*)([ \t]*)${RASH}(${RAISE_KNOB})[ \t]*(?=${DOWNSIDE})`, "gmu"),
    (_m, lead, space, act) => lead + space + "不要" + act.replace(/\s+$/u, "") + "。它"],
]

// 环境说明句(env_profile 的「本次核对的是……（……）。」,或模型改了开头的「这次核对的是」):去掉空白后一字不差的
// 只留第一句,措辞有一点不同的(多了实例名、时刻、后半句)都不动。整行只有这一句时连同换行去掉,不多留空行
const ENV_SENTENCE = /(?<=^|[。！？!?：:]|\*\*)[ \t]*(?:本次|这次)核对的是[^。！？!?\n]{1,200}。[ \t]*/gmu
// 回答首尾孤立的 XML 式标签(v1.7.2 rc9 二轮,回答结尾漏出「</final>」):只认不带属性的单个标签名(<final>、</answer> 这类),
// 只去掉整段开头、结尾的;正文中间的不动。在掩码之后跑,代码块、行内代码、HTML 注释里的不会落到首尾
const EDGE_TAG = String.raw`<\/?[A-Za-z][A-Za-z_-]{0,20}>`
const LEADING_TAGS = new RegExp(String.raw`^(?:[ \t\r\n]*${EDGE_TAG})+[ \t]*\r?\n?`, "u")
const TRAILING_TAGS = new RegExp(String.raw`(?:[ \t\r\n]*${EDGE_TAG})+[ \t\r\n]*$`, "u")
export function dropEdgeTags(text) {
  const out = text.replace(LEADING_TAGS, "").replace(TRAILING_TAGS, "")
  return out === text ? text : out + (text.endsWith("\n") && !out.endsWith("\n") ? "\n" : "")
}

function dropRepeatedEnvironment(text) {
  const seen = new Set()
  let out = "", pos = 0
  for (const m of text.matchAll(ENV_SENTENCE)) {
    const key = m[0].trim().replace(/^这次/u, "本次").replace(/[ \t]+/gu, "")
    if (!seen.has(key)) {
      seen.add(key)
      continue
    }
    const start = m.index
    let end = start + m[0].length
    const lineStart = text.lastIndexOf("\n", start - 1) + 1
    if (lineStart === start && (end === text.length || text[end] === "\n")) {
      end = Math.min(end + 1, text.length)
      if (text[end] === "\n" && text.slice(Math.max(lineStart - 2, 0), lineStart) === "\n\n") end += 1
    }
    out += text.slice(pos, start)
    pos = end
  }
  return out + text.slice(pos)
}

/**
 * 清理一段回答。返回 {text, changed: [类别…]}。
 * 先掩内网地址(红线要求,不受后面检查影响);再逐字去掉照抄进来的写给写作者的原话(answer-notes.js)与
 * 「阈值 0（存在即命中）」;其余口吻清理改动了数字集合时只交付掩过地址的文本、reverted 为真。数字集合以这两步之后的为准:
 * 原话里的数字(「最多 3 个」「P0/P1」)与检查门槛的 0 不是事实。
 * keep:不当编号处理的 E / R 编号集合(取自用户原话);keepAddresses:不掩的地址(用户原话里的、本会话登录过的实例)。
 * inspect:巡检正文的保守版(见 cleanInspectAnswer)。
 */
export function cleanAnswer(text, { keep = new Set(), keepAddresses = new Set(), inspect = false } = {}) {
  if (typeof text !== "string" || !text || text.length > MAX_CHARS) return { text, changed: [] }
  const base = maskPrivateAddresses(text, keepAddresses)
  const done = base === text ? [] : ["内网地址"]
  const { text: masked, saved, unwrapped } = mask(base)
  const expand = s => unmask(s, saved)
  // 只处理普通正文中的成对颜色标签。代码、申请原文与链接已经由 mask 保护。
  const plain = masked.replace(/<font\s+color\s*=\s*(?:"(?:#[a-f0-9]{3,8}|[a-z]+)"|'(?:#[a-f0-9]{3,8}|[a-z]+)'|#[a-f0-9]{3,8}|[a-z]+)\s*>([^<>]*)<\/font>/giu, "$1")
  const notes = scrubNotes(plain)
  const scrubbed = applyRules(notes, THRESHOLD_RULES)
  const steps = [
    ["写给写作者的话", s => applyRules(s, NOTE_RULES)],
    ["台账字段", s => applyRules(ledgerDetails(s, expand), LABEL_RULES)],
    ["台账编号", s => applyRules(s, idRules(keep, inspect ? INSPECT_ID_RULES : ID_RULES))],
    ["规则编号与检查码", s => applyRules(s, codeRules(keep))],
    ["内部流程词", s => applyRules(inspect ? applyRules(s, INSPECT_WORD_RULES) : s, WORD_RULES)],
    ["英文残留", s => applyRules(s, [...DIMENSION_RULES, ...ENGLISH_RULES])],
    ["劝阻句", s => applyRules(s, DISSUADE_RULES)],
    ["重复的环境句", dropRepeatedEnvironment],
    ["首尾标签", dropEdgeTags],
  ]
  let out = scrubbed
  const changed = [...(unwrapped ? ["行内代码"] : []), ...(plain === masked ? [] : ["颜色标签"]),
    ...(notes === plain ? [] : ["写给写作者的话"]), ...(scrubbed === notes ? [] : ["规则编号与检查码"])]
  for (const [name, step] of steps) {
    const next = step(out)
    if (next !== out && !changed.includes(name)) changed.push(name)
    out = next
  }
  if (!changed.length) return { text: base, changed: done }
  const cleaned = unmask(out, saved)
  if (!sameSet(factNumbers(expand(scrubbed)), factNumbers(cleaned))) return { text: base, changed: done, reverted: true }
  return { text: cleaned, changed: [...done, ...changed] }
}

/**
 * 巡检正文的保守版清理(v1.7.8):括注与方括号里的台账编号照留(巡检写作要求正文带编号),以编号作主语的退回原话
 * 改成给用户的说法,另加巡检收尾的几处内部说法;其余与 cleanAnswer 相同(数字集合对不上时只交付掩过地址的文本)。
 * 不补人工执行那句。出口(AnswerTone.text)与 inspect-turn.js 换上的正文都用它,落盘的 report.md 与回答是同一份。
 */
export function cleanInspectAnswer(text, { keep = new Set(), keepAddresses = new Set() } = {}) {
  return cleanAnswer(text, { keep, keepAddresses, inspect: true })
}

// ---------------------------------------------------------------- 处置要人工执行(v1.7.2 rc9)

// 本助手只读:回答里给了处置,就要交代由人经审批后执行。写作偶尔整段漏掉这一点(只写「由应用方核对并更新……」),
// 这时在处置那一节末尾补一句。全文已经写到「人工」的、没有处置小标题的(只答事实、只给下一步取证)都不动。
const DISPOSAL_HEADING = /^\*\*(?:处置方向|处置建议|处置|止血|根治)[^*\n]{0,16}\*\*[ \t]*$/mu
const SECTION_END = /^(?:#{1,6}\s|\*\*[^*\n]{1,30}\*\*[ \t]*$)/gmu
const MANUAL_SAID = /人工(?!智能)/u
export const MANUAL_NOTE = "以上处置都要经审批后由相应负责人人工执行，我这边只做只读诊断。"

export function ensureManual(text) {
  if (typeof text !== "string" || MANUAL_SAID.test(text)) return text
  const head = DISPOSAL_HEADING.exec(text)
  if (!head) return text
  SECTION_END.lastIndex = head.index + head[0].length
  const next = SECTION_END.exec(text)
  const end = next ? next.index : text.length
  const before = text.slice(0, end).replace(/\s+$/u, "")
  const after = text.slice(end).replace(/^\s+/u, "")
  return before + "\n\n" + MANUAL_NOTE + (after ? "\n\n" + after : "\n")
}

function isSummary(info) {
  return info?.role === "assistant" && Boolean(info.id) &&
    (info.summary === true || info.mode === "compaction" || info.agent === "compaction")
}

// 上下文压缩摘要的固定小节(podctl 的压缩提示词):事件没赶上时按正文再认一次
const SUMMARY_SHAPE = /^\s*##\s*(?:目标|Goal)\s*\n[\s\S]*\n##\s*(?:重要细节|Important Details)/u

// 本进程里建过的 AnswerTone(tool-scope.js 建的那一个)。inspect-turn.js 换上的正文(补注释、兜底正文)不再经过出口,
// 它掩地址时按这里记下的同一会话不掩的地址来,免得把出口放过的登录实例又掩掉。两个插件 import 的是同一个模块
const TONES = new Set()
const MAX_TONES = 8

/** 本会话不掩的地址(各 AnswerTone 记下的并集):用户原话里的、本会话(含子代理)登录过的实例。 */
export function keptAddresses(sessionID) {
  return new Set([...TONES].flatMap(tone => [...tone.addresses(sessionID)]))
}

/** 会话范围:哪些正文交给用户、要清理;哪些地址不掩。由 tool-scope.js 在 event / chat.message /
 *  tool.execute.before / tool.execute.after / experimental.text.complete 里接上。 */
export class AnswerTone {
  constructor(log = message => console.warn(message)) {
    this.log = log
    this.children = new Set()       // 子代理会话(带 parentID 创建的):正文是交给主代理的回包,不是交给用户的回答
    this.summaries = new Map()      // 会话 → 压缩摘要的消息编号
    this.sessions = new Map()       // 会话 → {agent, keep}(最近一条用户消息的智能体、原话里的编号)
    this.parents = new Map()        // 子代理会话 → 父会话(子代理里登录的实例也算父会话登录过的)
    this.known = new Map()          // 会话 → 不掩的地址:各条用户消息里的、本会话登录过的实例
    this.logins = new Map()         // 工具调用编号 → gaussdb-login 命令(tool.execute.before 记下,after 里取输出)
    TONES.add(this)
    if (TONES.size > MAX_TONES) TONES.delete(TONES.values().next().value)
  }

  addresses(sessionID) {
    return this.known.get(sessionID) || new Set()
  }

  allow(sessionID, found) {
    if (!sessionID || !found.size) return
    remember(this.known, sessionID, new Set([...this.addresses(sessionID), ...found]))
  }

  // 工具调用开始:只记 gaussdb-login 与自带登录的首诊命令
  toolStarted({ tool, callID }, args) {
    if ((tool === "bash" || tool === "shell") && callID && mayLogIn(args?.command)) {
      remember(this.logins, callID, String(args.command))
    }
  }

  // 工具调用结束:登录成功输出里的实例地址记到本会话与父会话。出错只记一行日志,不能挡住工具结果
  toolFinished({ sessionID, callID }, output) {
    try {
      const command = this.logins.get(callID)
      if (!command) return
      this.logins.delete(callID)
      const found = loginAddresses(command, output?.output)
      this.allow(sessionID, found)
      this.allow(this.parents.get(sessionID), found)
    } catch (error) {
      this.log("gsdb-answer-tone 登录地址没记上:" + String(error?.message || error).slice(0, 200))
    }
  }

  event(event) {
    const p = event?.properties
    if (event?.type === "session.created" && p?.info?.id && p.info.parentID) {
      remember(this.children, p.info.id)
      remember(this.parents, p.info.id, p.info.parentID)
    }
    if (event?.type === "message.updated" && isSummary(p?.info) && p.info.sessionID) {
      remember(this.summaries, p.info.sessionID, new Set([...(this.summaries.get(p.info.sessionID) || []), p.info.id]))
    }
    if (event?.type === "session.idle" && p?.sessionID) this.summaries.delete(p.sessionID)
    if (event?.type === "session.deleted" && p?.info?.id) {
      this.children.delete(p.info.id)
      this.summaries.delete(p.info.id)
      this.sessions.delete(p.info.id)
      this.parents.delete(p.info.id)
      this.known.delete(p.info.id)
    }
  }

  user({ sessionID, agent }, output) {
    if (!sessionID || output?.message?.role !== "user") return
    const parts = (output.parts || []).filter(part => part?.type === "text" && !part.synthetic)
    if (!parts.length) return
    const question = parts.map(part => part.text || "").join("\n")
    remember(this.sessions, sessionID, { agent: output.message.agent || agent, keep: keptIds(question) })
    this.allow(sessionID, addressesIn(question))
  }

  // 不交给用户的正文:子代理的回包、上下文压缩摘要
  notForUser({ sessionID, messageID }, text) {
    return this.children.has(sessionID) || Boolean(this.summaries.get(sessionID)?.has(messageID)) || SUMMARY_SHAPE.test(text)
  }

  // 清理本身出错时原样交付并记一行日志:出口清理不能让整条回答发不出去
  text(input, text) {
    try {
      if (typeof text !== "string" || this.notForUser(input || {}, text)) return text
      const session = this.sessions.get(input?.sessionID)
      // 巡检会话照样交给用户:地址照掩,口吻做保守版清理(正文里的引用编号照留),不补人工执行那句
      const inspect = session?.agent === INSPECT_AGENT
      if (SKIP_AGENTS.has(session?.agent)) return text
      const clean = inspect ? cleanInspectAnswer : cleanAnswer
      const result = clean(text, { keep: session?.keep, keepAddresses: this.addresses(input?.sessionID) })
      if (result.reverted) this.log("gsdb-answer-tone 清理后数字对不上，只掩地址、其余原样交付")
      else if (result.changed.length) this.log("gsdb-answer-tone 已清理：" + result.changed.join("、"))
      if (inspect) return result.text
      const out = ensureManual(result.text)
      if (out !== result.text) this.log("gsdb-answer-tone 处置一节补了人工执行的说明")
      return out
    } catch (error) {
      this.log("gsdb-answer-tone 清理没跑成:" + String(error?.message || error).slice(0, 200))
      return text
    }
  }
}

// 长跑的进程里会话只增不减(删会话的事件可能没有):各表只留最近 TRACKED 个
const TRACKED = 2000
function remember(store, key, value) {
  store.delete(key)
  if (store instanceof Map) store.set(key, value)
  else store.add(key)
  if (store.size > TRACKED) store.delete(store.keys().next().value)
}
