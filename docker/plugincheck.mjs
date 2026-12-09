// 插件加载自检(v1.6.1):按 opencode 的方式加载入口插件 —— import 插件文件(连带它 import 的所有文件),
// 入口文件的每个导出都会被 opencode 当作插件函数调用。opencode 1.18.27 加载插件失败(缺文件、语法错)时
// 不留任何日志,整个插件静默失效:入口插件 tool-scope.js 依赖的文件缺一个,权限核对、时限与证据门就全没了。
//
// 入口清单取自镜像里 /opt/agent/podctl.py 的 OPENCODE_PLUGINS(与 opencode 配置同一来源);单测用环境变量
// GSDB_PLUGINS(空格分隔的 file:// 地址)直接给。镜像构建时(docker/Dockerfile)与镜像冒烟(scripts/smoke-image.sh)
// 都用镜像里 opencode 自带的 Bun 跑:BUN_BE_BUN=1 opencode plugincheck.mjs
// 通过时打印一行「插件加载核对通过」并退出 0;拿不到清单退出 2;任何一个入口加载失败退出 1。
import { execFileSync } from "node:child_process"

const PODCTL_DIR = "/opt/agent"
const LIST = `import sys; sys.path.insert(0, ${JSON.stringify(PODCTL_DIR)}); import podctl; print(" ".join(podctl.OPENCODE_PLUGINS))`

function entryUrls() {
  if (process.env.GSDB_PLUGINS) return process.env.GSDB_PLUGINS.split(/\s+/).filter(Boolean)
  try {
    return execFileSync("python3", ["-I", "-c", LIST], {encoding: "utf8"}).split(/\s+/).filter(Boolean)
  } catch (err) {
    console.error(`插件加载核对:读不到 podctl.OPENCODE_PLUGINS:${err?.message || err}`)
    process.exit(2)
  }
}

const urls = entryUrls()
if (!urls.length) {
  console.error("插件加载核对:入口插件清单是空的")
  process.exit(2)
}

async function exportsOf(url) {
  const mod = await import(url)
  const names = Object.keys(mod)
  const bad = names.filter(name => typeof mod[name] !== "function")
  if (!names.length || bad.length) {
    throw new Error(names.length ? `导出了不是函数的 ${bad.join("、")}(opencode 会把每个导出当插件函数调用)` : "没有导出插件函数")
  }
  return names
}

const loaded = []
for (const url of urls) {
  const name = url.split("/").pop()
  try {
    loaded.push(`${name}(${(await exportsOf(url)).join("、")})`)
  } catch (err) {
    console.error(`插件加载失败:${name}:${err?.message || err}`)
    process.exit(1)
  }
}
console.log("插件加载核对通过:" + loaded.join(","))
