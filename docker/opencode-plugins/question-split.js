// 原话多问而首诊只交了一部分(v1.7.3):用户原话是编号列出的几问,本轮首诊的问题只覆盖其中一部分时,
// 首诊输出末尾提示一次还没交的那几条(另一问常在另一个实例上,要先登录它再首诊)。
// 只认行首编号(1. / 1、/ 1) / (1) / ①),至少两条且从 1、2 起;每条只取本行;只算带问句的条目(编号列的现象不算)。
// 是否已交按内容词重合:英文数字按词、中文按相邻两字(单字成段时按单字),去掉问句虚词后,这一条的内容词
// 有一半以上出现在本轮首诊问题里就算交过(模型改写过也认)。本轮同时在跑的首诊在执行前就登记(见 diagnosis-turn.js)。
const ITEM = /^[ \t]*(?:[(（][ \t]*(\d{1,2})[ \t]*[)）]|(\d{1,2})[ \t]*(?:[、．)）]|\.(?!\d))|([①②③④⑤⑥⑦⑧⑨]))[ \t]*(?=\S)/gmu
const CIRCLED = "①②③④⑤⑥⑦⑧⑨"
const ASK = /[？?]|吗|为什[么麼]|原因|根因|怎么|怎样|如何|哪|是什么|帮我|看下|看看|排查|诊断/u
const FILLER = /为什[么麼]|是什么|什么|原因|根因|怎么回事|怎么|怎样|如何|帮我|帮忙|看一下|看下|看看|一下|请问|卡在哪|在哪|哪里|吗|呢|吧|了|的/gu
const HEREDOC = /<<-?[ \t]*(['"]?)([A-Za-z_]\w*)\1/u
const QUERY_ARG = /(?:^|\s)--query(?:=|\s+)(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([^\s'"]+))/u
const COVERED_SHARE = 0.5
const EXCERPT_CHARS = 24
export const MAX_LISTED = 3

// 首诊命令交给首诊的问题:输入块正文(--query-stdin)或 --query 的取值;取不到时 undefined
export function triageQuestion(command) {
  const lines = String(command || "").split("\n")
  const block = lines[0].match(HEREDOC)
  if (block) {
    const end = lines.indexOf(block[2], 1)
    return lines.slice(1, end > 0 ? end : undefined).join("\n").trim() || undefined
  }
  const arg = lines[0].match(QUERY_ARG)
  return (arg?.[1] ?? arg?.[2] ?? arg?.[3])?.trim() || undefined
}

// 原话里编号列出的各条 → [{n, body}];不是从 1、2 起的两条以上时为 []
export function numberedItems(text) {
  const source = String(text || "")
  const marks = [...source.matchAll(ITEM)]
  const numbers = marks.map(m => Number(m[1] || m[2] || CIRCLED.indexOf(m[3]) + 1))
  if (marks.length < 2 || numbers[0] !== 1 || numbers[1] !== 2) return []
  return marks.map((m, i) => ({n: numbers[i], body: source.slice(m.index + m[0].length).split("\n", 1)[0].trim()}))
}

function contentWords(text) {
  const plain = String(text || "").toLowerCase().replace(FILLER, " ")
  const words = (plain.match(/[a-z0-9]+/gu) || []).filter(word => word.length >= 2)
  const pairs = (plain.match(/[一-鿿]+/gu) || []).flatMap(run => {
    const chars = [...run]
    return chars.length === 1 ? chars : chars.slice(1).map((ch, i) => chars[i] + ch)
  })
  return new Set([...words, ...pairs])
}

function covered(body, pool) {
  const words = [...contentWords(body)]
  return !words.length || words.filter(word => pool.has(word)).length / words.length >= COVERED_SHARE
}

// 带问句、内容词没在本轮首诊问题里出现过一半的那几条
export function uncoveredItems(question, asked = []) {
  const pool = new Set(asked.flatMap(text => [...contentWords(text)]))
  return numberedItems(question).filter(item => ASK.test(item.body) && !covered(item.body, pool))
}

function excerpt(body) {
  const chars = [...body]
  return chars.length > EXCERPT_CHARS ? chars.slice(0, EXCERPT_CHARS).join("") + "…" : body
}

// 提示一句(列出还没交的前几条);items 为空时 undefined
export function splitHint(items) {
  if (!items.length) return
  const listed = items.slice(0, MAX_LISTED).map(item => "第 " + item.n + " 条「" + excerpt(item.body) + "」").join("、")
  return "原话" + listed + "还没交给首诊：属另一问时先登录它所在的实例，用该条原文另跑首诊，各问判断交齐后统一写作。"
}

// 本轮还没提示过的漏项 → {note, shown}(shown 为这次列出的编号,同一条不再提示);没有时 undefined
export function pendingHint(question, asked, hinted = []) {
  const items = uncoveredItems(question, asked).filter(item => !hinted.includes(item.n)).slice(0, MAX_LISTED)
  const note = splitHint(items)
  return note ? {note, shown: items.map(item => item.n)} : undefined
}
