// 回答出口检查(v1.7.1):白名单条目的正文不得复述;「建议加入白名单的 SQL」区块的申请编号必须登记过。
// 规则与清理在技能公共代码 common/evidence/wl_answer.py(与证据门同一份申请记录):这里只在可能命中时起一次 Python,
// 把正文从标准输入交过去,命中就换成它清理后的正文(复述的那段换成一句说明、编号没登记的申请区块删去)。
// 检查本身跑不成(超时、输出不是 JSON)时原样放行并记一行日志:出口检查不能让整条回答发不出去。
// 诊断轮写好的最终回答(append):不论像不像 SQL 都查一遍,台账里有、回答里漏掉的申请区块由代码原样补在末尾。
// 一题几个实例合并写作时给的是本问题全部台账(数组),逐个带 --ledger;只有一份台账时参数与原来一致。
import { execFileSync } from "node:child_process"

const PYTHON = "/usr/local/bin/python3"
const CHECK = "/opt/agent/config/opencode/skills/common/evidence/wl_answer.py"
const TIMEOUT_MS = 8000
const MAX_CHARS = 200_000
// 有申请标题,或有一段像 SQL 的文字(select … from)才查;其余回答不起进程
const SUSPECT = /建议加入白名单的\s*SQL|\bselect\b[\s\S]{1,2000}?\bfrom\b/iu
const LEDGER = /^\/[a-zA-Z0-9_.:/-]+\.json$/u

export function wlSuspect(text) {
  return typeof text === "string" && text.length <= MAX_CHARS && SUSPECT.test(text)
}

const ledgerPath = file => typeof file === "string" && LEDGER.test(file) && !file.split("/").includes("..")

export function wlExitText(text, ledgerFile, {run = execFileSync, python = PYTHON, script = CHECK, append = false} = {}) {
  const files = [...new Set((Array.isArray(ledgerFile) ? ledgerFile : [ledgerFile]).filter(ledgerPath))]
  const ledger = files.length > 0
  const written = append && ledger && typeof text === "string" && text.length <= MAX_CHARS
  if (!written && !wlSuspect(text)) return text
  const args = ["-I", script, ...files.flatMap(file => ["--ledger", file]), ...(written ? ["--append-missing"] : [])]
  try {
    const out = run(python, args, { input: text, encoding: "utf8", timeout: TIMEOUT_MS, stdio: ["pipe", "pipe", "pipe"] })
    const result = JSON.parse(String(out).trim().split("\n").at(-1))
    if (result?.ok === false && typeof result.text === "string" && result.text.trim()) {
      console.warn("gsdb-wl-exit " + (Array.isArray(result.problems) ? result.problems.join("；") : "已清理"))
      return result.text
    }
  } catch (error) {
    console.warn("gsdb-wl-exit 检查没跑成:" + String(error?.message || error).slice(0, 200))
  }
  return text
}
