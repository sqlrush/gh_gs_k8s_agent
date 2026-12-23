// OpenCode 1.18.27 的内置 skill 会为附属文件清单启动 rg。诊断只需要安装时写好的正文。
import { readFile, realpath } from "node:fs/promises"
import { join } from "node:path"
import { fileURLToPath } from "node:url"

async function loadSkill(name, ctx, source, base) {
  if (typeof name !== "string" || !/^gaussdb-[a-z0-9]+(?:-[a-z0-9]+)*$/u.test(name))
    throw new Error("请从已安装的 GaussDB 技能中选择。")
  await ctx.ask({permission: "skill", patterns: [name], always: [name], metadata: {}})
  let text
  try {
    const root = await realpath(source)
    const path = join(root, name, "SKILL.md")
    if (await realpath(path) !== path) throw new Error("技能说明必须位于已安装的技能目录内。")
    text = await readFile(path, {encoding: "utf8", signal: ctx.abort})
  } catch (err) {
    if (err.code !== "ENOENT") throw err
    throw new Error("当前诊断环境未安装该技能：" + name)
  }
  const header = /^\uFEFF?---\r?\n(.*?)\r?\n---\r?\n/su.exec(text)
  const body = header && text.slice(header[0].length).trim()
  if (!body || /^name:[ \t]*(\S+)[ \t]*$/mu.exec(header[1])?.[1] !== name)
    throw new Error("安装的技能说明不完整或名称不符：" + name)

  // 保留原有标签和运行目录，供裁剪、技能跟踪及白名单顺序检查使用。
  const dir = join(base, name)
  return {
    title: "Loaded skill: " + name,
    metadata: {name, dir},
    output: ['<skill_content name="' + name + '">', "# Skill: " + name, "", body, "",
      "Base directory for this skill: " + dir, "技能中的相对路径以该目录为准。", "</skill_content>"].join("\n"),
  }
}

// 始终从镜像源目录读正文，返回给模型的相对路径以实际运行目录为准。
const source = fileURLToPath(new URL("../config/opencode/skills/", import.meta.url))
export const packagedSkill = {
  description: "按 available_skills 中的名称加载已安装的 GaussDB 技能及其操作说明。",
  args: {name: {type: "string", description: "技能名称，例如 gaussdb-login"}},
  execute: ({name}, ctx) => loadSkill(name, ctx, source, process.env.GSDB_SKILLS_DIR || "/data/config/opencode/skills"),
}
