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

// 只检索已登记条目的元数据。后续取数、申请均由原有技能决定，仍受白名单预算与权限约束。
// 按优先级排(与首诊内置必查 agent/common/triage/must_check.py 的 LOOKUPS 同一组「要什么」、同一顺序):
// 同时命中几类时取第一类(v1.7.7;原先要求恰好命中一类,分区维护里又提到删除时一类也不查)。
const LOOKUPS = [
  [/重复键|主键冲突|唯一键冲突|duplicate key value/iu, "主键序列与表最大键值 last_value is_called increment_by max_id"],
  [/分区.{0,20}(?:维护|删除|截断|清理|切换)|全局索引/u, "分区表全局索引与可用性 pg_index indisusable index_usable"],
  [/(?:重启|宕机|被杀掉|重新拉起|自动拉起|中间表|非日志表)[\s\S]{0,65}(?:清空|是空的|为空|空了|丢失|不见|消失|没了|没有数据)/u, "表持久性和非日志表 pg_class relpersistence"],
  [/(?:外键|父表|主表).{0,40}(?:清理|删除|慢|删)|(?:删|清理).{0,40}(?:慢|耗时|分钟)/u, "父表外键约束和子表索引前导列 pg_constraint pg_index"],
  // 权限类(v1.7.7):单独的 permission denied 也算;操作系统层面的(路径 / 程序名 / 引号 + 冒号之后、后跟括号、同一行写了文件路径)不算,与 must_check.PRIVILEGE 同一口径
  [/permission denied for (?:schema|relation|table)|(?:ERROR|FATAL|错误)[:：]\s*permission denied|^(?![^\n]*\/[^\s/]+\/)[^\n]*?(?<![A-Za-z0-9_.\/\\"')]: )(?<![A-Za-z0-9_.\/\\"')]:)permission denied(?!\s*\()|(?:表|模式).{0,16}(?:无权|权限不足)/imu, "实际角色的模式 USAGE 和表 SELECT 权限 schema_usage can_read"],
  [/触发器|(?:流水|明细).{0,16}(?:不涨|不再新增|不再更新|没有新增)/u, "触发器定义与启用状态 pg_trigger tgenabled"],
  [/conflict with recovery|与恢复冲突|备库.{0,20}冲突/iu, "备库回放冲突分类 pg_stat_database_conflicts confl_snapshot confl_lock"],
  [/idle in transaction|空闲事务|事务中空闲|连接越来越多.{0,20}挂着/iu, "事务中空闲会话按应用与语句归并 pg_stat_activity state xact_start query application_name"],
  [/连接数超限|too many connections|数据库连接限额/iu, "业务库连接限制 pg_database datconnlimit"],
]

function allowsLookup(text) {
  return !/(?:不(?:要|需|用|许|得)|别|勿|禁止|禁用|无需|仅|只需|只看|不再).{0,18}(?:查|取数|调用|白名单|检索|目录|解释|使用|登录|连库|执行|操作)|(?:白名单|旁路).{0,10}(?:关|禁)|多实例|两件事|do not|don't|without (?:running|querying)/iu.test(text)
}

export function firstReadCommand(receipt, parts) {
  const args = receipt?.first_read
  if (!Array.isArray(args) || typeof receipt.session !== "string" || !receipt.session || !Array.isArray(parts)) return
  const target = ledgerArgs(receipt)
  const text = parts.filter(p => p.type === "text").map(p => p.text).join("\n")
  if (!target || !allowsLookup(text)) return
  if (args.length === 2 && args[0] === "gaussdb-sqltune" && typeof args[1] === "string" &&
      /^[1-9][0-9]{0,19}$/u.test(args[1]) && /查询|执行计划|跑批|超时|变慢|SQL/iu.test(text)) {
    const until = Math.floor(Math.min(receipt.deadline_ms ?? Infinity, Date.now() + 25000) / 1000)
    if (Number.isSafeInteger(until) && until * 1000 > Date.now())
      return DIAGNOSE + " plan-branch" + target + " " + args[1] + " --branch-deadline " + until
  }
  if (args.length === 3 && args[0] === "gaussdb-health" && args[1] === "--include" &&
      args[2] === "overview,conn,xact" && /挂着|积压|挂起|不动|没提交|未提交|事务中空闲|idle in transaction/iu.test(text))
    return DIAGNOSE + " record" + target + " -- gaussdb-health --include overview,conn,xact"
  if (args.length === 1 && args[0] === "gaussdb-vacuum" && /can['’]t fit xid into page|事务号(?:回收|回卷|冻结|跨度)/iu.test(text))
    return DIAGNOSE + " record" + target + " -- gaussdb-vacuum"
  const prefix = DIAGNOSE + " record" + target + " --follow-evidence -- "
  let key
  if (args[0] === "gaussdb-memanalyze" && /内存|memory|OOM/iu.test(text)) {
    if (args.length === 2 && args[1] === "snapshot") return prefix + "gaussdb-memanalyze snapshot"
    if (args[1] === "history") key = "gaussdb-memanalyze history"
  } else if (args[0] === "gaussdb-topsql" && /CPU|处理器|计算负载/iu.test(text)) {
    key = "gaussdb-topsql"
  }
  const period = args.slice(key === "gaussdb-topsql" ? 1 : 2)
  const minute = v => typeof v === "string" && /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/u.test(v)
  if (!key || period.length !== 4 || period[0] !== "--from" || period[2] !== "--to" ||
      !minute(period[1]) || !minute(period[3]) || period[1] >= period[3]) return
  return prefix + key + " --from '" + period[1] + "' --to '" + period[3] + "'"
}

export function catalogCommand(receipt, parts) {
  if (receipt?.catalog_search !== true || typeof receipt.session !== "string" || !receipt.session) return
  const target = ledgerArgs(receipt)
  if (!target || !Array.isArray(parts)) return
  const text = parts.filter(p => p.type === "text").map(p => p.text).join("\n")
  if (!allowsLookup(text)) return
  const hit = LOOKUPS.find(([pattern]) => pattern.test(text))
  if (!hit) return
  // 不把提问或 SQL 拼进命令，仅保留一个结构明确的模式.表名。
  const name = text.match(/\b[A-Za-z_][A-Za-z_0-9]{0,62}\.[A-Za-z_][A-Za-z_0-9]{0,62}\b/u)?.[0]
  const need = hit[1] + (name ? " " + name : "")
  return "python3 $GSDB_SKILLS_DIR/gaussdb-whitelist/scripts/whitelist.py search" + target + " --need '" + need + "'"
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
  // 自动首查可能串行追加两次只读取证。checkCommand 仍会按本轮剩余时间截短。
  const timeout = command.includes(" --follow-evidence -- ") ? 75000 : 30000
  const args = {command, description, workdir: directory, timeout}
  const call = {id: "call_" + randomUUID(), type: "function", function: {name: "bash", arguments: JSON.stringify(args)}}
  const base = {id: "gsdb-submit-" + randomUUID(), created: Math.floor(Date.now() / 1000), model: request.model}
  if (!request.stream) return Response.json({...base, object: "chat.completion", choices: [
    {index: 0, message: {role: "assistant", content: null, tool_calls: [call]}, finish_reason: "tool_calls"}]})
  const event = (delta, finish_reason) => "data: " + JSON.stringify({...base, object: "chat.completion.chunk",
    choices: [{index: 0, delta, finish_reason}]}) + "\n\n"
  return new Response(event({role: "assistant", tool_calls: [{index: 0, ...call}]}, null) +
    event({}, "tool_calls") + "data: [DONE]\n\n", {headers: {"Content-Type": "text/event-stream"}})
}
