// 回答出口的内网地址掩码(v1.7.2)。红线「绝对沉默条款」:服务器 IP(连接的数据库实例 IP 除外)以及以 10.、192.168.
// 开头的字符串(用户自行输入的数据库 IP 除外)都是不得输出的敏感信息;「输出屏蔽规则」要求交付前掩掉。
// 172.16.0.0/12 同属私有网段,一并处理;各段带前导零的写法(10.01.2.3、192.168.001.1)照样认。
//   · 掩成「x.x.x.99」:前三段都换成 x、只留最后一段(掩后的写法不以任何网段前缀开头;不用 * 号,免得被当成强调)。
//   · 不掩的只按事实认,不按地址前后的措辞猜它是不是实例:
//       - 用户原话里出现过的地址(同一会话的各条用户消息);
//       - 本会话(含它的子代理)登录过的实例地址:只认 gaussdb-login(login.py)自己那一段输出 ——「# 已登录」标题到
//         它后面第一张表为止:会话句柄行「（<实例> / <库>）」、「| 项 | 值 |」表里「实例 IP（dataIp）」「目标」两行;
//         --status 的「| 句柄 | 应用 | 目标 | 数据库 | 最后使用 |」表的「目标」列。这几处是 login.py 的固定写法,
//         单测与 login.py 源码逐字核对;登录输出里别的地址(按应用汇总的来源、可选实例清单)、同一条命令里
//         接着跑的别的脚本输出的表格都不算。登录命令认整条路径,也认先 cd 到技能目录再跑 scripts/login.py 的写法。
//     拿不到这两样事实时一律掩:漏掩违反红线,多掩一个实例地址不违反。
//   · 版本号不是地址:紧跟在「版本 / 版本号 / version / 内核 / kernel / build / release」后面(中间可隔一个产品名)、
//     紧跟在产品名(GaussDB / openGauss / PostgreSQL / MogDB,可带「Kernel / 内核」)后面、或后面紧跟「版」字的
//     四段数字不掩。
// 申请区块、代码块、HTML 注释怎么分区由调用方(answer-tone.js)决定。本文件不是入口插件,不依赖 npm 包。

const OCTET = String.raw`(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d|0\d{1,2})`    // 末一支:带前导零的写法(01、001)
const PREFIX = String.raw`(?:10\.${OCTET}|192\.168|172\.0?(?:1[6-9]|2\d|3[01]))`
const ADDRESS = String.raw`(?<![0-9A-Za-z_.])${PREFIX}\.${OCTET}\.${OCTET}(?![0-9A-Za-z_]|\.\d)`
const ADDRESS_RE = new RegExp(ADDRESS, "gu")
const PRODUCT = String.raw`(?<![A-Za-z])(?:GaussDB|openGauss|PostgreSQL|MogDB)(?:[ \t]+(?:Kernel|内核))?`
const VERSION_WORD = String.raw`(?:版本号?|内核|(?<![A-Za-z])(?:version|kernel|build|release))`
const VERSION_BEFORE = new RegExp(
  String.raw`(?:${VERSION_WORD}[ \t]*[：:=为是]?[ \t]*(?:${PRODUCT}[ \t]*)?|${PRODUCT}[ \t]*[：:=]?[ \t]*)$`, "iu")
const VERSION_AFTER = /^[ \t]*版/u
const LOOK_BEHIND = 40
const LOOK_AHEAD = 4

// gaussdb-login 的输出(agent/skills/gaussdb-login/scripts/login.py 的 _handle_banner、_describe、_status)
const LOGIN_COMMAND = /gaussdb-login\/scripts\/login\.py\b/u
// 先 cd 到技能目录再跑:「cd …/gaussdb-login && python3 scripts/login.py」「cd …/gaussdb-login/scripts && python3 login.py」
const LOGIN_DIR = /(?:^|[\s/'"=])gaussdb-login(?:\/scripts)?\/?(?=$|[\s'";&|)])/u
const LOGIN_SCRIPT = /(?:^|[\s;&|('"])(?:\.\/)?(?:scripts\/)?login\.py\b/u
const LOGIN_HEAD = /^# 已登录[ \t]*$/gmu
const LOGIN_BANNER = /^\*\*会话句柄：`[^`\n]+`\*\*（([^\s/（）]+) \/ /u
const LOGIN_TABLE = /^\|[ \t]*项[ \t]*\|[ \t]*值[ \t]*\|[ \t]*$/u
const LOGIN_ROW = /^\|[ \t]*(?:实例 IP（dataIp）|目标)[ \t]*\|[ \t]*([^\s|]+)/u
const SECTION_STOP = /^[ \t]*(?:\||#)/u          // 「# 已登录」之后的第一张表或下一个标题
const STATUS_HEAD = new RegExp(String.raw`^\|[ \t]*${["句柄", "应用", "目标", "数据库", "最后使用"].join(String.raw`[ \t]*\|[ \t]*`)}` +
  String.raw`[ \t]*\|[ \t]*\n\|[-:| \t]+\|[ \t]*$`, "mu")
const STATUS_TARGET = 3                 // 「| 句柄 | 应用 | 目标 |」按「|」切开后的下标

/** 掩码写法:前三段换成 x,只留最后一段。 */
export function maskedAddress(address) {
  return ["x", "x", "x", address.split(".")[3]].join(".")
}

export function addressesIn(text) {
  return new Set(String(text ?? "").match(ADDRESS_RE) || [])
}

function isVersion(text, start, length) {
  const end = start + length
  return VERSION_BEFORE.test(text.slice(Math.max(0, start - LOOK_BEHIND), start)) ||
    VERSION_AFTER.test(text.slice(end, end + LOOK_AHEAD))
}

/** 掩掉内网地址;keep 里的(用户原话里的、本会话登录过的实例)与版本号不掩。没有可掩的地址时原样返回。 */
export function maskAddresses(text, keep = new Set()) {
  return text.replace(ADDRESS_RE, (address, offset, whole) =>
    keep.has(address) || isVersion(whole, offset, address.length) ? address : maskedAddress(address))
}

// 表格到第一行非表格行(含空行)为止
function tableRows(lines) {
  const end = lines.findIndex(line => !line.trimStart().startsWith("|"))
  return end < 0 ? lines : lines.slice(0, end)
}

function statusTargets(output) {
  const head = STATUS_HEAD.exec(output)
  if (!head) return []
  const rows = tableRows(output.slice(head.index + head[0].length).replace(/^\n/u, "").split("\n"))
  return rows.map(line => line.split("|")[STATUS_TARGET] || "")
}

// login.py 自己那一段:「# 已登录」标题到它后面的第一张表(或下一个标题)为止。句柄行只认标题与这张表之间的;
// 行只认这张表里连续的,且这张表得是「| 项 | 值 |」表。同一条命令里接着跑的别的脚本的输出一概不看
function describedTargets(output) {
  const values = []
  for (const head of output.matchAll(LOGIN_HEAD)) {
    const lines = output.slice(head.index + head[0].length).split("\n")
    const stop = lines.findIndex(line => SECTION_STOP.test(line))
    const first = stop < 0 ? lines.length : stop
    for (const line of lines.slice(0, first)) values.push(LOGIN_BANNER.exec(line)?.[1])
    if (stop < 0 || !LOGIN_TABLE.test(lines[stop])) continue
    for (const line of tableRows(lines.slice(stop + 1))) values.push(LOGIN_ROW.exec(line)?.[1])
  }
  return values.filter(Boolean)
}

/** 一次 bash 调用若是 gaussdb-login,取出 login.py 报出的当前连接实例地址;别的命令、别的输出一律是空集。 */
export function loginAddresses(command, output) {
  if (!isLoginCommand(command) || typeof output !== "string") return new Set()
  const values = [...statusTargets(output), ...describedTargets(output)]
  return new Set(values.flatMap(value => [...addressesIn(value)]))
}

export function isLoginCommand(command) {
  const text = String(command ?? "")
  return LOGIN_COMMAND.test(text) || (LOGIN_DIR.test(text) && LOGIN_SCRIPT.test(text))
}
