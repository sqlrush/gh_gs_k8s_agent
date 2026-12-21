// 回答出口里技能报告的内部写法(v1.7.2,由 answer-tone.js 引入):写作时照搬进正文的规则编号、检查码、检查门槛、
// 英文维度名,换成给用户看的中文说法。只换写法,不改事实;数字核对在 answer-tone.js 的 cleanAnswer 里。
//   · gaussdb-vacuum 的规则编号 R1–R4:「命中 R3、R4」「属于 R4」「原因是 R4：……」「被 R4 阻塞」换成规则名或去掉编号。
//     不跟在「命中」后面的,只认这一行在谈清理、死元组或回收的(「R2 机房的库」「R4 与 R3 两张报表」不动);
//     用户原话里出现过的编号一律不动。编号后的括注:在解释这条规则的(与规则名有两个以上相同的实词汉字、不带数字)
//     只留解释,别的(「autovacuum 清理中，已运行 N 秒」)照留在规则名后面;「R4：……」冒号后面要有三个以上才算在讲这条规则;
//   · 检查码:词表里的(gaussdb-vacuum 的四个)换成规则名,单独放在反引号里的也算;词表外的只在「发现 / 命中」点名处去掉;
//   · 「阈值 0（存在即命中）」「阈值 0，存在即命中」:存在即命中就是阈值 0 的意思,整段去掉。这一步先于数字核对
//     (见 answer-tone.js),这个 0 是检查的门槛,不是读数;
//   · 英文维度名(gaussdb-health 的 DIM_LABELS 与 gaussdb-vacuum 的 Dead Tuples)挨着中文时换成中文简称;
//     连接概况的「active N、idle N、IIT N」换成「活跃 N、空闲 N、事务中空闲 N」。
// 规则名、检查码、维度名由 docker/tests/test_answer_codes_units.py 与技能源码逐字核对,技能改了要同步这里。
//
// 不依赖 npm 包;本文件不是入口插件,导出的不是插件函数。

// ---------------------------------------------------------------- 规则编号与检查码

// gaussdb-vacuum 的四条规则(scripts/rules.py 的 _CODES,规则名取自它的 SKILL.md)。by:「被 R4 阻塞」里换上的主语
export const VACUUM_RULES = new Map([
  ["R1", { code: "VACUUM_OVERDUE", name: "autovacuum 没追上" }],
  ["R2", { code: "VACUUM_DISABLED", name: "autovacuum 在这张表上被关掉了" }],
  ["R3", { code: "VACUUM_DEAD_RATIO", name: "死元组比例高" }],
  ["R4", { code: "VACUUM_XMIN_BLOCKED", name: "有更老的事务挡着回收", by: "更老的事务" }],
])
const CODE_NAMES = new Map([...VACUUM_RULES.values()].map(rule => [rule.code, rule.name]))
// 「R1~R4」这类范围里的不算点名某一条
const RULE = String.raw`(?<![0-9A-Za-z_])(?<!R[1-4][ \t]*[~～–—-][ \t]*)R[1-4](?![0-9A-Za-z_])(?![ \t]*[~～–—-][ \t]*R[1-4])`
const RULE_LIST = String.raw`${RULE}(?:[ \t]*(?:[、/]|和|与|及)[ \t]*${RULE})*`
export const RULE_RE = new RegExp(RULE, "gu")
// 检查码:全大写、下划线连起来的至少两段。词表外的(可能是表名、指标名)只在「发现 / 命中 / 提示」点名时去掉
const CODE = String.raw`(?<![0-9A-Za-z_])[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+(?![0-9A-Za-z_])`
const KNOWN = [...CODE_NAMES.keys()].join("|")
const KNOWN_CODE = String.raw`(?<![0-9A-Za-z_])(?:${KNOWN})(?![0-9A-Za-z_])`
const KNOWN_ALONE = new RegExp("^`[ \\t]*(" + KNOWN + ")[ \\t]*`$", "u")
const CODE_VERB = "(?:发现|命中|提示|触发)"
const HIT = "命中(?!率)"
const CJK_NEXT = String.raw`(?:[ \t]+(?=[\u3400-\u9fff]))?`     // 换成中文规则名后,后面紧接中文的空格一并去掉
// 不跟在「命中」后面的编号只在这一行谈清理、死元组或回收时换
const VACUUM_TOPIC = /vacuum|死元组|回收|膨胀/iu
const LINE_HEAD = /^[ \t]*(?:(?:[-*+>]|#{1,6}|\d{1,3}[.、)）])[ \t]*)?$/u
const HAN = /[\u3400-\u9fff]/gu
const ASCII_WORD = /[0-9A-Za-z_]/

const together = names => names.length < 2 ? names.join("") : names.slice(0, -1).join("、") + "和" + names.at(-1)
const ruleNames = list => list.match(RULE_RE).map(id => VACUUM_RULES.get(id).name)
const quote = name => "「" + name + "」"

/** 行内代码里只有一个词表检查码(`VACUUM_XMIN_BLOCKED`)时返回这个码:口吻清理把它当正文处理;否则返回空串。 */
export function bareCode(span) {
  return KNOWN_ALONE.exec(span)?.[1] || ""
}

function lineAt(whole, offset) {
  const start = whole.lastIndexOf("\n", offset - 1) + 1
  const end = whole.indexOf("\n", offset)
  return { head: whole.slice(start, offset), line: whole.slice(start, end < 0 ? whole.length : end) }
}

const onTopic = (offset, whole) => VACUUM_TOPIC.test(lineAt(whole, offset).line)

// 说明文字是在讲这条规则:与规则名相同的实词汉字至少 need 个(规则名没这么多的要全有);引号里的规则名不算
const FUNCTION_HAN = new Set("的了是在和与及有")
function overlaps(id, text, need) {
  const name = new Set((VACUUM_RULES.get(id).name.match(HAN) || []).filter(ch => !FUNCTION_HAN.has(ch)))
  const own = text.replace(/「[^」\n]*」/gu, "").match(HAN) || []
  return new Set(own.filter(ch => name.has(ch))).size >= Math.min(need, name.size)
}
// 括注是在解释规则(「回收被阻塞」;不是「已运行 N 秒」这类状态):不带数字,与规则名有两个相同的实词汉字
const explains = (id, note) => !/\d/.test(note) && overlaps(id, note, 2)

// 「R4：有更老的事务挡着回收」:冒号后面讲的就是这条规则,编号和冒号去掉;行首(可带列表标记)留原来的空格,
// 「**R4：……**」留下开头的加粗。「R3、R4：……」冒号管的是整组编号,不动
function ruleLabel(match, lead, open, id, close, rest, offset, whole) {
  if ((close && !open) || !overlaps(id, rest, 3)) return match
  const { head } = lineAt(whole, offset)
  if (/(?:[、/]|和|与|及)[ \t]*$/u.test(head)) return match
  const bold = open && !close ? open : ""
  if (bold || LINE_HEAD.test(head)) return lead + bold
  return ASCII_WORD.test(head.at(-1) || "") && ASCII_WORD.test(rest[0]) ? " " : ""
}

const CODE_RULES = [
  // 编号后面随文解释过的只留解释:「同时命中了 R3（死元组比例高）和 R4（…）」→「同时命中了「死元组比例高」和「…」」;
  // 括注不是在解释规则的(「R4（autovacuum 清理中，已运行 9 秒）」)这里不动,下面换成规则名、括注照留
  [new RegExp(String.raw`(?<=(?:${HIT}|规则)[^。；;\n]{0,40})[ \t]*(${RULE})[ \t]*[（(]([^（）()\n]{1,30})[）)]`, "gu"),
    (match, id, note) => explains(id, note) ? quote(note) : match],
  // 「（命中 R4）」→「（有更老的事务挡着回收）」
  [new RegExp(String.raw`([（(])[ \t]*${HIT}了?[ \t]*(${RULE_LIST})[ \t]*(?=[）)])`, "gu"),
    (_m, open, list) => open + ruleNames(list).join("、")],
  // 「命中 R3、R4」→「命中「死元组比例高」和「有更老的事务挡着回收」」
  [new RegExp(String.raw`(${HIT}了?)[ \t]*(${RULE_LIST})${CJK_NEXT}`, "gu"),
    (_m, verb, list) => verb + together(ruleNames(list).map(quote))],
  // 「表上标了 R3、R4」「标为 R4」:这一行在谈清理、死元组或回收时同上
  [new RegExp(String.raw`(标了|标为|标记为|标着|报了|报出)[ \t]*(${RULE_LIST})${CJK_NEXT}`, "gu"),
    (match, verb, list, offset, whole) => onTopic(offset, whole) ? verb + together(ruleNames(list).map(quote)) : match],
  // 「命中」分句里余下的编号:「命中「死元组偏多」、R4（autovacuum 清理中）」
  [new RegExp(String.raw`(?<=${HIT}[^。；;\n]{0,40})[ \t]*(${RULE})(?=[ \t]*(?:[（(、，,；;。）)]|和|与|及|$))`, "gmu"),
    (match, id, offset, whole) => onTopic(offset, whole) ? quote(VACUUM_RULES.get(id).name) : match],
  // 表格里整格是编号的:「| R3、R4（autovacuum 清理中） |」→「| 死元组比例高、有更老的事务挡着回收（…） |」
  [new RegExp(String.raw`(?<=\|[ \t]*)(${RULE_LIST})(?=[ \t]*[（(|])`, "gu"),
    (match, list, offset, whole) => onTopic(offset, whole) ? ruleNames(list).join("、") : match],
  // 「原因是 R4：有更老的事务阻挡了回收」「- **R3**：死元组比例高，……」
  [new RegExp(String.raw`([ \t]*)(\*\*)?(${RULE})(\*\*)?[ \t]*[：:](?!\d)[ \t]*(?=([^，,。；;\n]{2,60}))`, "gmu"), ruleLabel],
  // 「被 R4 阻塞」→「被更老的事务阻塞」
  [new RegExp(String.raw`被[ \t]*(${RULE})[ \t]*(?=阻塞|阻挡|挡住|挡着|卡住|拦住|拖住|拖着)`, "gu"),
    (match, id, offset, whole) => VACUUM_RULES.get(id).by && onTopic(offset, whole) ? "被" + VACUUM_RULES.get(id).by : match],
  // 分句末尾的「属于 R4」「主要原因是 R4」
  [new RegExp(String.raw`(属于|归为|就是|即|是|为|在于)[ \t]*(${RULE_LIST})(?=[ \t]*(?:[。，,；;）)！!？?]|$))`, "gmu"),
    (match, verb, list, offset, whole) => onTopic(offset, whole)
      ? verb + together(ruleNames(list).map(quote)) + (verb === "属于" || verb === "归为" ? "的情形" : "") : match],
  // 括号里只有检查码:「（发现 LOCK_X_Y）」「（VACUUM_XMIN_BLOCKED）」
  [new RegExp(String.raw`[ \t]*[（(][ \t]*(${CODE_VERB}?)[ \t]*(${CODE})[ \t]*[）)]`, "gu"),
    (match, verb, code) => verb || CODE_NAMES.has(code) ? "" : match],
  // 括注以检查码开头:「（VACUUM_XMIN_BLOCKED，两处都报同一个会话）」→「（两处都报同一个会话）」
  [new RegExp(String.raw`([（(])[ \t]*(${CODE_VERB}?)[ \t]*(${CODE})[ \t]*[，,；;][ \t]*`, "gu"),
    (match, open, verb, code) => verb || CODE_NAMES.has(code) ? open : match],
  // 分句里点名的检查码:「，提示 VACUUM_XMIN_BLOCKED；」词表里的换成规则名,其余整段去掉
  [new RegExp(String.raw`([ \t]*[，,][ \t]*)(${CODE_VERB})[ \t]*(${CODE})(?=[ \t]*(?:[，,；;。）)]|$))`, "gmu"),
    (_m, lead, verb, code) => CODE_NAMES.has(code) ? lead + verb + CODE_NAMES.get(code) : ""],
  // 其余位置的词表检查码换成规则名(「命中」之后加引号)
  [new RegExp(String.raw`(${HIT}了?)?[ \t]*(${KNOWN_CODE})${CJK_NEXT}`, "gu"),
    (_m, verb, code) => verb ? verb + quote(CODE_NAMES.get(code)) : CODE_NAMES.get(code)],
]

/** 规则编号与检查码的清理规则。keep:用户原话里出现过的编号(R4 这类可能是对象名),碰到就整段不动。 */
export function codeRules(keep = new Set()) {
  return CODE_RULES.map(([re, fn]) => [re, (...args) => {
    const ids = String(args[0]).match(RULE_RE) || []
    return ids.some(id => keep.has(id)) ? args[0] : fn(...args)
  }])
}

// ---------------------------------------------------------------- 检查门槛

// gaussdb-vacuum 的 rules.py 给阻塞回收的检查写的门槛「0（存在即命中）」,模型也会写成「阈值 0，存在即命中」「阈值 0 即命中」
const ZERO = String.raw`阈值[ \t]*[=＝]?[ \t]*0(?![\d.])[ \t]*(?:[（(][ \t]*(?:存在|出现)即命中[ \t]*[）)]|[，,、]?[ \t]*(?:存在|出现)?即命中)`
export const THRESHOLD_RULES = [
  // 「（阈值 0，存在即命中）」整个括注
  [new RegExp(String.raw`[ \t]*[（(][ \t]*${ZERO}[ \t]*[）)]`, "gu"), () => ""],
  // 括注以它开头:「（阈值 0（存在即命中）；……）」→「（……）」
  [new RegExp(String.raw`([（(])[ \t]*${ZERO}[ \t]*[；;，,][ \t]*`, "gu"), (_m, open) => open],
  // 分句里的:「……，阈值 0，存在即命中）」「……，阈值 0 即命中，……」
  [new RegExp(String.raw`[ \t]*[，,；;][ \t]*${ZERO}(?=[ \t]*(?:[）)；;，,。]|$))`, "gmu"), () => ""],
]

// ---------------------------------------------------------------- 英文维度名

// gaussdb-health 的维度名与中文简称(scripts/model.py 的 DIM_LABELS),外加 gaussdb-vacuum 的维度名(scripts/rules.py 的 DIMENSION)
export const DIMENSIONS = new Map([
  ["Overview", "概览"], ["Wait Events", "等待事件"], ["Slow SQL", "慢 SQL"], ["Long & Idle Transactions", "长事务与空闲事务"],
  ["Dead Tuples & Bloat", "死元组与膨胀"], ["Lightweight Locks (LWLock)", "轻量锁"],
  ["Transaction Locks & Blocking Chains", "锁与阻塞链"], ["Connections", "连接"], ["Connections by App", "按应用的连接"],
  ["Idle-in-Transaction by Statement", "事务中空闲（按语句）"], ["Checkpoint / WAL / Archiving", "Checkpoint/WAL/归档"],
  ["Replication / Standby", "复制"], ["Schema / Objects", "对象"], ["Transactions / Concurrency", "事务与并发"],
  ["Storage Usage", "占用量"], ["WAL / Write Sources", "WAL 写入来源"], ["Evaluation Window", "评估时段"],
  ["Window Load", "时段负载"], ["Window Transactions", "时段事务"], ["Window IO / Temp / Checkpoint", "时段 IO/临时文件/Checkpoint"],
  ["Window Waits", "时段等待"], ["Window Top SQL", "时段 Top SQL"], ["Window Active Sessions by App", "时段活跃会话（按应用）"],
  ["Host CPU", "主机 CPU"],
  ["Dead Tuples", "死元组"],
])
export const VACUUM_DIMENSION = "Dead Tuples"
const escape = s => s.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&")
const DIM_NAMES = [...DIMENSIONS.keys()].sort((a, b) => b.length - a.length).map(escape).join("|")
const NEAR_CJK = /[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]/u
const PRINTABLE = /[\x21-\x7e]/

// 挨着中文(或后面跟「概况」)才换;英文句子里的不动。「Overview 概况」→「概览」,其余「X 概况」→「中文简称概况」;
// 前面已经写了简称开头的中文(「主机 Host CPU」)时只换后半(「主机 CPU」)
function dimension(match, lead, name, trail, survey, offset, whole) {
  const prev = whole[offset - 1] || "", next = whole[offset + match.length] || ""
  if (!survey && !NEAR_CJK.test(prev) && !NEAR_CJK.test(next)) return match
  const full = DIMENSIONS.get(name)
  const han = /^[\u3400-\u9fff]+/u.exec(full)?.[0] || ""
  const label = han && han !== full && whole.slice(0, offset).endsWith(han) ? full.slice(han.length).trimStart() : full
  const tail = survey ? (label.endsWith("概览") ? "" : "概况") : ""
  const keepLead = prev && PRINTABLE.test(label[0]) ? lead : ""
  const keepTrail = !survey && PRINTABLE.test(label.at(-1)) ? trail : ""
  return keepLead + label + tail + keepTrail
}

export const DIMENSION_RULES = [
  [new RegExp(String.raw`([ \t]*)(?<![0-9A-Za-z_\-/&])(${DIM_NAMES})(?![0-9A-Za-z_\-])([ \t]*)(概况)?`, "gu"), dimension],
  // 连接概况的标题行(gaussdb-health collectors.py 的 headline)
  [/([ \t]*)(?<![0-9A-Za-z_])active[ \t]*(\d+)[ \t]*([、，,])[ \t]*idle[ \t]*(\d+)[ \t]*([、，,])[ \t]*IIT[ \t]*(\d+)(?![\d.])/gu,
    (_m, lead, active, sep1, idle, sep2, iit, offset, whole) =>
      (PRINTABLE.test(whole[offset - 1] || "") ? lead : "") + `活跃 ${active}${sep1}空闲 ${idle}${sep2}事务中空闲 ${iit}`],
]
