import { randomUUID } from "node:crypto"

export const MISSING_MATERIAL = "本轮尚未取得通过校验的诊断素材，暂时无法给出根因和处置。"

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

export function directCommand(receipt) {
  const { direct_judgment: judgment, ledger_file: ledger, session } = receipt
  if (!judgment || judgment.status !== "confirmed" || !Array.isArray(judgment.root_causes) ||
      judgment.root_causes.length !== 1 || !judgment.root_causes[0]?.candidate_id) return
  if (typeof ledger !== "string" || !/^\/[a-zA-Z0-9_.:/-]+\.json$/.test(ledger) ||
      ledger.split("/").includes("..") || (session && !/^[a-z0-9]{4,16}$/.test(session))) return
  const handle = session ? " --session " + session : ""
  return "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py render" + handle +
    " --ledger " + ledger + " --judgment - <<'JSON'\n" + JSON.stringify(judgment) + "\nJSON"
}

// 返回真正的工具请求，由引擎执行原有 bash 权限、入口、超时与证据校验。此处没有工具结果。
export function submitTool(request, command, directory) {
  const tool = request.tools?.find(t => t.type === "function" && t.function?.name === "bash")
  if (!tool) return
  const args = {command, description: "提交本次首诊的已确证候选", workdir: directory, timeout: 30000}
  const call = {id: "call_" + randomUUID(), type: "function", function: {name: "bash", arguments: JSON.stringify(args)}}
  const base = {id: "gsdb-submit-" + randomUUID(), created: Math.floor(Date.now() / 1000), model: request.model}
  if (!request.stream) return Response.json({...base, object: "chat.completion", choices: [
    {index: 0, message: {role: "assistant", content: null, tool_calls: [call]}, finish_reason: "tool_calls"}]})
  const event = (delta, finish_reason) => "data: " + JSON.stringify({...base, object: "chat.completion.chunk",
    choices: [{index: 0, delta, finish_reason}]}) + "\n\n"
  return new Response(event({role: "assistant", tool_calls: [{index: 0, ...call}]}, null) +
    event({}, "tool_calls") + "data: [DONE]\n\n", {headers: {"Content-Type": "text/event-stream"}})
}
