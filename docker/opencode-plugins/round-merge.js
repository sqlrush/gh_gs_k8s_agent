// 一题问到几个实例(v1.7.1 rc6):每个实例各自首诊、各自提交判断,写作合并本问题全部台账的素材,回答逐个实例覆盖。
// 只有本轮首诊过两个及以上**不同实例**、且首诊都要求提交判断时才合并;只有一份台账(或同一实例重跑首诊)时
// 这里什么都不做,收口、写作与出口核对和原来逐字节一致。
// 实例按首诊回执的 instance(实例 + 诊断库键名的哈希)认;同一实例重跑首诊以最后一次为准,交了旧台账也算这个实例交过。

const titleOf = index => "【实例 " + (index + 1) + " 的写作素材】"

export const MERGE_HEAD = count => "本问题涉及 " + count + " 个实例，下面依次是各实例经证据门核对的写作素材。" +
  "最终回答逐个实例写清结论与处置（每个实例单独成段，实例名称用素材里的说法），不要把一个实例的结论或数字套到另一个实例上；" +
  "各实例素材里的白名单申请区块都原样保留。"

// 首诊回执 → 本轮按实例记下的台账与该台账的提交 / 记账命令(要求提交判断的首诊才算一个要交的实例)
export function roundTargets(prev, final) {
  const targets = {...(prev?.targets || {})}
  const instances = {...(prev?.instances || {})}
  const commands = {...(prev?.commands || {})}
  if (final?.ledger && final.file) {
    const key = final.instance || final.ledger
    instances[final.ledger] = key
    commands[final.ledger] = {file: final.file, submit: final.submit, record: final.record}
    if (final.require) targets[key] = final.ledger
  }
  return {targets, instances, commands}
}

// 本轮要交判断的不同实例达到两个及以上(截止线据此按复合档顺延,见 diagnosis-turn.js extendPending)
export const multi = pending => Object.keys(pending?.targets || {}).length > 1
const instanceOf = (pending, ledger) => pending?.instances?.[ledger] || ledger

// 还没提交判断的实例 → 该实例最近一次首诊的台账编号(按首诊先后)
export function unsubmitted(pending, rendered = pending?.rendered || {}) {
  return Object.entries(pending?.targets || {}).filter(([key]) => !Object.hasOwn(rendered, key)).map(([, ledger]) => ledger)
}

// 已交的素材按首诊先后排(不在要交之列的实例交了也带上,排在后面)
function ordered(pending, rendered = pending?.rendered || {}) {
  const keys = Object.keys(pending?.targets || {}).filter(key => Object.hasOwn(rendered, key))
  return [...keys, ...Object.keys(rendered).filter(key => !keys.includes(key))].map(key => rendered[key])
}

function material(final, file) {
  const sections = Array.isArray(final.sections) ? final.sections : [final.answer]
  return {ledger: final.ledger, file, sections, fallback: final.fallback ?? final.answer}
}

export function mergedSections(items) {
  return [MERGE_HEAD(items.length), ...items.flatMap((item, index) => [titleOf(index), ...item.sections])]
}

function mergedFallback(items) {
  const texts = items.map(item => item.fallback).filter(text => typeof text === "string" && text.trim())
  return texts.length ? texts.map((text, index) => titleOf(index) + "\n\n" + text.trim()).join("\n\n") : undefined
}

// 合并后的收口状态:写作素材是各实例素材依次排开,出口按全部台账核对申请区块
export function mergedState(items, ledger) {
  return {sections: mergedSections(items), fallback: mergedFallback(items), ledger, environment: undefined,
    file: items.at(-1)?.file, files: items.map(item => item.file).filter(Boolean)}
}

function waitingNote(pending, rendered, rest) {
  const total = Object.keys(pending.targets).length
  const submit = pending.commands?.[rest[0]]?.submit
  return ["", "本问题首诊过 " + total + " 个实例，已提交 " + Object.keys(rendered).length + " 份判断；还有 " + rest.length +
    " 个实例没提交判断（台账 " + rest.join("、") + "）。请对它同样取证后提交判断，全部提交后统一进入写作，回答逐个实例覆盖。",
  ...(submit ? ["提交命令（照抄执行，判断 JSON 按该实例的实测改写）：", submit] : [])].join("\n")
}

// 提交判断的回执(写作素材或成文回答)到了。单实例返回 undefined,调用方照原路径收口;
// 多实例时记下这份素材:还有实例没交 → {pending, note}(本轮继续,提交 / 记账命令换成下一个没交的实例);
// 都交齐了 → {closed}(合并后的收口状态)。
export function mergeSubmission(prev, final, file) {
  if (!multi(prev)) return
  const rendered = {...(prev.rendered || {}), [instanceOf(prev, final.ledger)]: material(final, file)}
  const rest = unsubmitted(prev, rendered)
  if (!rest.length) return {closed: mergedState(ordered(prev, rendered), final.ledger)}
  const next = prev.commands?.[rest[0]] || {}
  return {
    pending: {...prev, rendered, ledger: rest[0], file: next.file || prev.ledgers?.[rest[0]] || prev.file,
      submit: next.submit, record: next.record, direct: undefined},
    note: waitingNote(prev, rendered, rest),
  }
}

// 截止收尾:已经交过判断的实例素材在前,还没交的这一份收尾素材在后;没有已交的素材时只有收尾素材(与原来一致)
export function closingSections(pending, material) {
  const done = ordered(pending)
  return done.length ? mergedSections([...done, {sections: [material]}]) : [material]
}

export function closingFallback(pending, fallback) {
  const done = ordered(pending)
  return done.length ? mergedFallback([...done, {fallback}]) || fallback : fallback
}

// 收尾后出口核对申请区块用的台账:已交过判断的实例的台账加上收尾的这一份;没有已交的素材时 undefined
export function closingFiles(pending) {
  const done = ordered(pending)
  return done.length ? [...new Set([...done.map(item => item.file), pending.file].filter(Boolean))] : undefined
}

// 截止时证据门降级包收口:已交过判断的实例素材在前,降级包正文作为这一份的素材;没有已交的素材时 undefined(照原路径直接交降级正文)
export function packState(pending) {
  const done = ordered(pending)
  if (!done.length) return
  const text = pending.pack.rendered_markdown
  return {...mergedState([...done, {sections: [text], fallback: text, file: pending.file}], pending.pack.ledger_id),
    question: pending.question}
}
