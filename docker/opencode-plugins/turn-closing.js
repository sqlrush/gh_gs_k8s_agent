// 诊断轮截止收尾：本轮已有首诊台账、到截止线仍没通过证据门时，不再只交一句「尚未取得素材」。
// 先用台账走一次降级渲染（common/evidence/deferred.py --ledger，缺证结论照常存档，这份文本就是兜底），
// 再发一次不带工具的收尾写作：素材是降级渲染、本轮 record 记进台账的实测（v1.6.1）和本轮技能脚本输出摘录，
// 只写结论未定、已查到的事实、缺口和下一步。
// 收尾在「现有截止线」与「提问后 150 / 260 秒」中更早者开始，写作到提问后 175 / 295 秒硬中止，中止或失败就交兜底。
import { execFileSync } from "node:child_process"
import { readFileSync, statSync } from "node:fs"
import { dropStatements } from "./answer-notes.js"
import { TOOL_MARKER, responseSummary } from "./writing-response.js"

const CLOSEOUT = "/opt/agent/config/opencode/skills/common/evidence/deferred.py"
export const ANALYSIS_DEADLINE_MS = 150000
export const COMPOUND_DEADLINE_MS = 260000
const WRITE_UNTIL_MS = { [ANALYSIS_DEADLINE_MS]: 175000, [COMPOUND_DEADLINE_MS]: 295000 }
const MIN_WRITE_MS = 8000
const NOTE_CHARS = 3000
const NOTES_CHARS = 12000
const MAX_RECORDED = 40       // 与单次 record 的条数上限(common/evidence/skillrec.py MAX_ITEMS)一致
const RECORDED_CHARS = 300
const RECORD_SOURCE = "record:"  // common/evidence/skillrec.py SOURCE_PREFIX
const MAX_LEDGER_BYTES = 20 * 1024 * 1024
const NUMERALS = ["一", "二", "三"]
const SKILL_COMMAND = /^\s*python3?\s+["']?[^\s"']*\/gaussdb-[a-z0-9-]+\/scripts\/[A-Za-z0-9_]+\.py["']?(?:\s|$)/u

// 收尾写作要求(v1.7.2 rc7):不让模型对用户说「取证时间已到」这类内部流程,开头直接讲现有证据说明了什么、还差哪一环
// 第 4 条(v1.7.2 rc8):下一步先写查证动作;可以再写附条件的处置方向(若确认是什么、由谁经审批后人工执行),不写语句。
// v1.7.7:素材下一步里的风险、回退、复验照原句保留(原来「不给处置方案的细节」让它们在转述时被删掉),
// 素材没写的不自己编;素材里已实测的状态不改写成「若确认」。模型照抄时连带抄进来的改库语句由 closingAnswer 去掉。
// v1.7.8:不再一刀切要求写成「根因还没确证」——一次问到几个实例时已过核对的那份素材写明了根因已确证,照写;没写明已确证的
// 原因仍不得写成已确证。容量、配置、权限、核对类问题不是故障,按所问作答,不套现象、根因、处置的故障写法。第 4 条原文不动。
export const CLOSING_RULES = "现在不能再调用任何工具。请只根据上面的收尾素材，用中文给用户写一份答复，" +
  "写成连贯的段落（可用轻量小标题，不用「已查到的事实：」「缺口：」这类标签），不提取证时间、截止、收尾、证据门这类内部流程：\n" +
  "1. 开头直接回答用户问的事：现有证据能说明什么；还有没确定的，说清是哪一环；\n" +
  "2. 已查到的事实只转述素材里出现过的数字、对象名和时刻，原样照抄，不换算、不补充；\n" +
  "3. 还没确证的判断，写清还差哪些证据才能确证；\n" +
  "4. 下一步先写查证动作（例如「建议由 DBA 核对某对象的某项记录」），不写任何会改动数据库的语句或命令；" +
  "可以再写附条件的处置方向（「若确认是……，由谁经审批后人工执行……」），不写成已确定的处置。" +
  "素材下一步里写了风险、回退、复验的，照原句保留；素材没写的不自己编；不写 SQL。" +
  "素材里已经实测到的状态，照读数直接写，不改写成「若确认」。\n" +
  "已实测的对象状态可以明确报告，归因仍需单列。区分实际执行与申请待批，列出未取到的字段及其可能支持或排除的判断。" +
  "承接最能解释现象的线索，分开讲状态、可能的触发操作、作用机制和替代解释。不能用当前状态推断历史，也不要用同一份缓存推断趋势。" +
  "涉及按语句归并的会话，保留应用、账号、各组原始语句特征、数量和时间分布，说明处置影响与复核方法。" +
  "问的是容量、配置、权限、核对这类问题（不是故障排查）的，按所问直接作答，给读数、对照和结论，" +
  "不套「现象、根因、处置」的故障写法，不写「对不上所报现象」。" +
  "素材里写明「根因已确证」的那部分照写确证；素材没写明已确证的原因，一律不得写成已确证的根因。"

// 单一诊断已有实测，且剩下的取证时间不够再走一次与上次相同的模型往返时，保留写作时间。
// 不延长原有时限。快速模型、待补采、复合诊断及已提交的判断仍按原流程处理。
export function reserveWriting(pending, recorded, now = Date.now()) {
  // 在原有 30 秒窗口内为台账回传和本地收尾预留 4 秒。
  const remaining = pending.deadline - now
  if (!pending.ledger || !pending.file || pending.compound || pending.pack || !Number.isFinite(pending.stepMs) ||
      pending.stepMs < 12000 || remaining <= 0 || remaining > Math.min(30000, pending.stepMs + 4000)) return false
  try {
    return recorded(pending.file).length > 0
  } catch {
    return false
  }
}

export function ledgerCloseout(file, reason = "采集时间已到") {
  const out = execFileSync("/usr/local/bin/python3", ["-I", CLOSEOUT, "--ledger", file, "--reason", reason],
    { encoding: "utf8", timeout: 5000, stdio: ["ignore", "pipe", "pipe"] })
  return JSON.parse(out)
}

// 本轮的收尾时刻：提问后 150 秒（复合题 260 秒）封顶。
export function turnCap(started, compound) {
  return started + (compound ? COMPOUND_DEADLINE_MS : ANALYSIS_DEADLINE_MS)
}

export function writeUntil(pending) {
  const cap = pending.compound ? COMPOUND_DEADLINE_MS : ANALYSIS_DEADLINE_MS
  const started = Number.isFinite(pending.started) ? pending.started : pending.deadline - cap
  return started + WRITE_UNTIL_MS[cap]
}

export function noteTitle(tool, args) {
  if (tool === "task") return "子代理分支 " + String(args?.description || "").slice(0, 80)
  if ((tool === "bash" || tool === "shell") && SKILL_COMMAND.test(args?.command || "")) {
    return String(args.command).split("\n", 1)[0].slice(0, 200)
  }
}

export function appendNote(notes = [], title, text) {
  const body = text.length > NOTE_CHARS ? text.slice(0, NOTE_CHARS) + "\n…（以下截断）" : text
  const kept = [...notes, { title, text: body }]
  const size = list => list.reduce((total, note) => total + note.title.length + note.text.length, 0)
  while (kept.length > 1 && size(kept) > NOTES_CHARS) kept.shift()
  return kept
}

// record 条目（「[编号] 摘要（来源）」）：只收非空字符串，条数封顶留最新的，每条截长。
export function recordedFacts(value) {
  if (!Array.isArray(value)) return []
  return value.filter(line => typeof line === "string" && line.trim()).slice(-MAX_RECORDED)
    .map(line => line.trim().slice(0, RECORDED_CHARS))
}

// 本轮台账里 diagnose.py record 记下的已证实实测（来源带 record: 前缀，读数取自技能输出）。
// 转换规则标成推断（kind=inferred）或未证实（confirmed=false，如累计榜条目）的不列：收尾写作只能把实测当事实转述。
// 台账 JSON 没写 kind / confirmed 时按台账默认值（measured、已证实）；confirmed 是 null、0、"false" 等都算未证实。
// 摘要为空时退回口径与读数。台账读不了就当没有。
function recordedLine(item) {
  if (typeof item?.source !== "string" || !item.source.startsWith(RECORD_SOURCE) || typeof item.id !== "string") return
  // 与 EvidenceItem.from_dict 同一口径:confirmed 没写或字面 true 才算已证实
  if ((item.kind ?? "measured") !== "measured" || (item.confirmed !== undefined && item.confirmed !== true)) return
  const value = typeof item.value === "object" && item.value !== null ? JSON.stringify(item.value) : item.value
  const reading = typeof item.metric === "string" && item.metric && value != null ? item.metric + " = " + value : ""
  const text = (typeof item.summary === "string" ? item.summary.trim() : "") || reading
  if (text) return "[" + item.id + "] " + text + "（" + item.source + "）"
}

export function ledgerRecorded(file) {
  try {
    if (statSync(file).size > MAX_LEDGER_BYTES) return []
    const items = JSON.parse(readFileSync(file, "utf8"))?.items
    return Array.isArray(items) ? recordedFacts(items.map(recordedLine)) : []
  } catch {
    return []
  }
}

// 收尾素材的开头一句只给写作看,不写内部流程词,免得被照抄进正文(v1.7.2 rc7)
export const CLOSING_HEAD = "以下是收尾素材：只能按这些已查到的内容写，没写明已确证的不当作已确证。"

// 素材按「台账降级模板 → record 记进台账的实测 → 未经核对的脚本输出摘录」排列，没有的节不出现，序号连续。
export function closingMaterial(fallback, notes = [], recorded = []) {
  const blocks = [["台账中已核实的事实与缺口（证据门降级模板原文）：", fallback.trim()]]
  if (recorded.length) {
    blocks.push(["本轮用 record 记进台账的实测（读数取自技能输出，方括号里是证据编号）：", ...recorded.map(line => "- " + line)])
  }
  if (notes.length) {
    blocks.push(["本轮技能脚本输出摘录（原文，未经证据门核对；只能当作已查到的事实转述，不能据此断言根因）：",
      ...notes.flatMap((note, index) => ["", "### 命令 " + (index + 1) + "：" + note.title, note.text.trim()])])
  }
  return [CLOSING_HEAD,
    ...blocks.flatMap(([title, ...body], index) => ["", NUMERALS[index] + "、" + title, ...body])].join("\n")
}

export function closingRequest(writing) {
  const { stream, stream_options, ...rest } = writing
  return { ...rest, stream: false, messages: [...writing.messages, { role: "user", content: CLOSING_RULES }] }
}

function acceptable(data) {
  const choice = data?.choices?.[0]
  const text = choice?.message?.content
  return choice?.finish_reason === "stop" && !choice.message.tool_calls?.length && typeof text === "string" &&
    Boolean(text.trim()) && !TOOL_MARKER.test(text) ? text : undefined
}

// 一次收尾写作:写好了返回 { text, usage },失败(非 200、异常、空正文)返回 { reason, usage };引擎取消时照常抛出。
async function closingOnce(send, body, budget, signal) {
  const controller = new AbortController()
  const relay = () => controller.abort()
  const timer = setTimeout(relay, budget)
  signal?.addEventListener?.("abort", relay)
  try {
    const response = await send(body, controller.signal)
    if (!response.ok) {
      return { reason: "模型服务返回 HTTP " + response.status + "，响应体：" + (await responseSummary(response) || "（空）") }
    }
    const data = JSON.parse(await response.text())
    // 照原句保留素材时连带抄进来的改库语句去掉(v1.7.7,answer-notes.js dropStatements);兜底文本不过这道拦截
    const written = dropStatements(acceptable(data))
    return written?.trim() ? { text: written, usage: data.usage } :
      { reason: "收尾正文为空、未完成或含工具协议", usage: data.usage }
  } catch (error) {
    if (signal?.aborted) throw error
    return { reason: controller.signal.aborted ? "写作到时限仍未返回" : "收尾写作响应无法读取或解析：" + (error?.name || error) }
  } finally {
    clearTimeout(timer)
    signal?.removeEventListener?.("abort", relay)
  }
}

// 写作请求到 until 硬中止；引擎取消时照常抛出。失败(非 200、异常、空正文)记日志,离 until 还够写一次就再写一次
// (v1.7.8,原来第一次失败就静默交兜底文本),两次都不行交兜底文本。
export const CLOSING_ATTEMPTS = 2

export async function closingAnswer(send, body, fallback, until, signal) {
  let usage
  for (let attempt = 1; attempt <= CLOSING_ATTEMPTS; attempt++) {
    const budget = until - Date.now()
    if (budget < MIN_WRITE_MS) {
      if (attempt > 1) console.warn("gsdb-diagnosis-closing 离写作时限不足 " + MIN_WRITE_MS + " 毫秒，不再重写，交兜底文本")
      break
    }
    const result = await closingOnce(send, body, budget, signal)
    if (result.text) return result
    usage = result.usage ?? usage
    console.warn("gsdb-diagnosis-closing 第 " + attempt + " 次收尾写作失败：" + result.reason)
  }
  return usage ? { text: fallback, usage } : { text: fallback }
}
