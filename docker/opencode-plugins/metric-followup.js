// 限定在明确的两类只读短问。只读本次登录回包和上一轮真正成功的工具，绝不从问句或答案提取命令参数。
export function metricIntent(parts) {
  if (parts?.length !== 1 || parts[0].type !== "text") return
  const q = parts[0].text.replace(/\s+/gu, "").replace(/用中文回答。?$/u, "")
  if (q.length > 96 || /不要|不必|无需|不用|别查|先别|停止|禁止|不再|不查|切换|换库|改查|假设|演示|为什么|原因|如何|脚本|命令|[;；]/u.test(q)) return
  if (/^(?:(?:应用|业务|客户)(?:侧|端|方)?(?:刚|已经|已)?(?:处理|调整|修复|重启)(?:了|过)?(?:一下)?[，,。]?)?(?:请|再|帮我|看下|查下|复查|一下|现在|目前|已|是否|已经|锁等待|阻塞)*恢复(?:了|了吗|没有|了没|吗)?[?？。]?$/u.test(q)) return "recheck"
  if (/^(?:和|跟|与|对比|相比|比)?(?:昨天|昨日)(?:的)?(?:同期|同一?时间段?|同一?时段)(?:相比|比|对比)?(?:呢|怎么样|如何)?[?？。]?$/u.test(q)) return "compare"
  if (/(?:几条|多少|数量|几对)/u.test(q) && /锁阻塞关系|锁堵塞关系|锁等待关系|锁阻塞边/u.test(q)) return "lock-count"
  if (/(?:最近|上)(?:一|1)?个?完整小时/u.test(q) && /数据库总耗时|DBtime/iu.test(q) && /锁等待/u.test(q)) return "timing"
}

const DIAG = "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py "
function shell(history, id) {
  return history.filter(m => m.info.role === "assistant" && m.info.parentID === id)
    .flatMap(m => m.parts).filter(p => p.type === "tool" && (p.tool === "bash" || p.tool === "shell"))
    .map(p => p.state)
}

function success(state) {
  return state?.status === "completed" && state.metadata?.exit === 0 && typeof state.output === "string"
}

// 跑完了但退出码不是 0(脚本报错,例如最近完整小时缺整点快照)
function failed(state) {
  const exit = state?.metadata?.exit
  return state?.status === "completed" && Number.isInteger(exit) && exit !== 0
}

export function metricCommand(history, id, op) {
  const users = history.filter(m => m.info.role === "user")
  if (users.at(-1)?.info.id !== id) return
  const current = shell(history, id)
  if (op === "lock-count" || op === "timing") {
    const last = current.at(-1)
    if (!success(last) || current.filter(success).length !== 1 ||
        !/^python3?\s+["']?[^\s;|&]+\/gaussdb-login\/scripts\/login\.py["']?\s+[^;|&\n]*$/u.test(last.input?.command)) return
    const handle = last.output.match(/^# 已登录\s+\*\*会话句柄：`([a-z0-9]{4,16})`\*\*/u)?.[1]
    if (handle) return DIAG + op + " --session " + handle
    return
  }
  if (current.length || users.length < 2) return
  const prev = shell(history, users.at(-2).info.id).at(-1)
  const match = String(prev?.input?.command).match(/^python3?\s+["']?[^\s;|&]+\/gaussdb-diagnose\/scripts\/diagnose\.py["']? (timing|lock-count|recheck) --session ([a-z0-9]{4,16})( --lockwait)?$/u)
  if (!match) return
  // 首问 timing 没取到读数时追问昨天同期(v1.7.8):照样代发 compare,不给快照编号,由 --last-hour 凭会话按 timing 的口径定两段
  if (!success(prev)) return op === "compare" && match[1] === "timing" && failed(prev) ?
    DIAG + "compare --session " + match[2] + " --last-hour" : undefined
  if (op === "recheck" && (match[1] === "lock-count" || (match[1] === "recheck" && match[3])))
    return DIAG + "recheck --session " + match[2] + " --lockwait"
  if (op !== "compare" || match[1] !== "timing") return
  const pair = prev.output.trimEnd().split("\n").at(-1).match(/^仅追问昨天同期时使用：compare (--cur-begin (\d+) --cur-end (\d+) --base-begin (\d+) --base-end (\d+))$/u)
  if (pair && +pair[4] < +pair[5] && +pair[5] < +pair[2] && +pair[2] < +pair[3])
    return DIAG + "compare --session " + match[2] + " " + pair[1]
}
