import { randomUUID } from "node:crypto"

// 用户可见的兜底答复(v1.7.2 rc9 二轮):不用「素材」这个内部词
export const MISSING_MATERIAL = "本轮尚未取得通过校验的诊断结果，暂时无法给出根因和处置。"

// 仅纠正把明确的查因请求误送到应急快报的调用。普通提速用语不等同于先留证、先止血。
export function diagnosisQuestion(parts) {
  const question = parts.filter(part => part.type === "text").map(part => part.text).join("\n")
  if (/回放|(?:看|展示|回顾|回看)(?:一下)?(?:上次|本次|之前的)?排查过程|处置后复查|复查.{0,12}是否恢复/u.test(question)) return
  if (/数据库版本|版本号|主备角色|登录账号|登录用户/u.test(question) &&
      !/变慢|超时|阻塞|卡[住死顿]|异常|故障|根因/u.test(question)) return
  const positive = question.replace(/(?:无需|不必|不需要|不要|不用|先别|别)(?:先)?(?:做)?(?:应急|止血|留证)/gu, "")
  if (/(?:先|优先|立即|紧急|马上)(?:帮我|给我|协助|进行|请|做|给出|给|提供|\s)*(?:留证|保全证据|止血|恢复业务)|应急(?:模式|快报|处理|止血|留证)|preserve evidence|containment first/iu.test(positive)) return
  if (/原因|主因|根因|诊断|排查|为什[么麼]|root cause|diagnos/iu.test(question)) return question
}

export function triageCommand(prefix, question) {
  const mark = ["QUESTION", "EOF", "SQL", "JSON"].find(value => !question.split("\n").includes(value))
  if (!mark) throw new Error("原问题含输入块的所有结束标记，请用标准首诊命令提交。")
  return prefix + " <<'" + mark + "'\n" + question + "\n" + mark
}

const DIAGNOSE = "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py"

// 回执里的台账文件与会话句柄拼进命令前先核对写法；不合格返回 undefined（不拼命令）。
function ledgerArgs({ ledger_file: ledger, session }) {
  if (typeof ledger !== "string" || !/^\/[a-zA-Z0-9_.:/-]+\.json$/.test(ledger) ||
      ledger.split("/").includes("..") || (session && !/^[a-z0-9]{4,16}$/.test(session))) return
  return (session ? " --session " + session : "") + " --ledger " + ledger
}

export function directCommand(receipt) {
  const { direct_judgment: judgment } = receipt
  if (!judgment || judgment.status !== "confirmed" || !Array.isArray(judgment.root_causes) ||
      judgment.root_causes.length !== 1 || !judgment.root_causes[0]?.candidate_id) return
  const target = ledgerArgs(receipt)
  if (target) return DIAGNOSE + " render" + target + " --judgment - <<'JSON'\n" + JSON.stringify(judgment) + "\nJSON"
}

// 技能实测记进本轮台账的命令（diagnose.py record：record 自己执行白名单只读技能，读数记入台账并编号）。
// 与上面的提交命令同一写法，台账与句柄取自首诊回执；技能名与参数由模型按要补的实测填。
export function recordCommand(receipt) {
  const target = ledgerArgs(receipt)
  if (target) return DIAGNOSE + " record" + target + " -- <技能名> <参数…>"
}

// 首诊回执里照抄即可执行的提交块（common/triage/summary.py submission_block 生成，与首诊摘要末尾同一写法）。
// 插件只原样转进每次请求的提醒，不自己拼；块必须是本次台账的 render 命令并以 JSON 结束标记收尾。
export function submitCommand(receipt) {
  const block = typeof receipt?.submission === "string" ? receipt.submission.trim() : ""
  const ledger = receipt?.ledger_file
  if (!block || block.length > 6000 || typeof ledger !== "string" || !ledger) return
  const lines = block.split("\n")
  const command = lines.find(line => /^python3 \S*\/gaussdb-diagnose\/scripts\/diagnose\.py render\b/u.test(line))
  if (!command?.includes(" --ledger " + ledger + " ") || !command.endsWith(" <<'JSON'") || lines.at(-1) !== "JSON") return
  return block
}

// 返回真正的工具请求，由引擎执行原有 bash 权限、入口、超时与证据校验。此处没有工具结果。
export function submitTool(request, command, directory, description = "提交本次首诊的已确证候选") {
  const tool = request.tools?.find(t => t.type === "function" && t.function?.name === "bash")
  if (!tool) return
  const args = {command, description, workdir: directory, timeout: 30000}
  const call = {id: "call_" + randomUUID(), type: "function", function: {name: "bash", arguments: JSON.stringify(args)}}
  const base = {id: "gsdb-submit-" + randomUUID(), created: Math.floor(Date.now() / 1000), model: request.model}
  if (!request.stream) return Response.json({...base, object: "chat.completion", choices: [
    {index: 0, message: {role: "assistant", content: null, tool_calls: [call]}, finish_reason: "tool_calls"}]})
  const event = (delta, finish_reason) => "data: " + JSON.stringify({...base, object: "chat.completion.chunk",
    choices: [{index: 0, delta, finish_reason}]}) + "\n\n"
  return new Response(event({role: "assistant", tool_calls: [{index: 0, ...call}]}, null) +
    event({}, "tool_calls") + "data: [DONE]\n\n", {headers: {"Content-Type": "text/event-stream"}})
}
