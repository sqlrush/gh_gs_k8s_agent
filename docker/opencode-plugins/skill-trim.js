// 诊断轮首诊之后再加载其他技能时，去掉正文里的「回答模板」「本行知识库」两节（连着加载两三份
// 子技能正文就可能有两万多 token，把上下文推过压缩阈值）。终答走证据门的写作素材，用不到技能自带的模板；
// 知识库取舍在首诊和证据门里做。安全红线保留。两节都以注入块的结束标记为界（开始标记可在标题前一行），
// 且不跨过下一个二级标题；找不到就原样放行。
const SECTIONS = [
  /^(?:<!-- ANSWER-TEMPLATE:BEGIN[^\n]*\n)?## 回答模板[^\n]*\n(?:(?!^## )[^])*?<!-- ANSWER-TEMPLATE:END -->[^\n]*\n?/mu,
  /^(?:<!-- KB-CONTRACT:BEGIN[^\n]*\n)?## 本行知识库[^\n]*\n(?:(?!^## )[^])*?<!-- KB-CONTRACT:END -->[^\n]*\n?/mu,
]
const SKILL_NAME = /^<skill_content name="(gaussdb-[a-z0-9-]+)">/u
const KEEP = new Set(["gaussdb-diagnose"])
const NOTE = "> 诊断轮已省略本技能的「回答模板」「本行知识库」两节：终答按证据门的写作素材组织，知识库取舍以首诊和证据门为准。\n"

export function trimSkillBody(text) {
  if (typeof text !== "string") return text
  const name = text.match(SKILL_NAME)?.[1]
  if (!name || KEEP.has(name)) return text
  let trimmed = text
  for (const section of SECTIONS) trimmed = trimmed.replace(section, "")
  if (trimmed === text) return text
  const at = trimmed.lastIndexOf("\n\nBase directory for this skill:")
  return at < 0 ? trimmed.replace(/\n<\/skill_content>$/u, "\n" + NOTE + "</skill_content>") :
    trimmed.slice(0, at) + "\n\n" + NOTE.trimEnd() + trimmed.slice(at)
}
