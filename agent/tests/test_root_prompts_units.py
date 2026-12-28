"""根提示词与技能提示词的现场要求(2026-11-04)。

① 诊断环境与知识库导入环境各一份根提示词(AGENTS.md / AGENTS-kb-import.md,后者只在容器版的导入镜像里);
② 提示词里不出现指代行方的「客户」(「客户端」「客户表」等业务 / 技术用语除外);
③ 根提示词里不出现版本号、日期、改动标记;
④ 检索顺序:本行知识库 → 镜像里的根规范(/workspace/docs/) → 模型自带知识;根规范模板不得引用。
"""
import pathlib
import re

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
ROOT_PROMPTS = [p for p in (_ROOT / "AGENTS.md", _ROOT / "AGENTS-kb-import.md") if p.exists()]
PROMPTS = ROOT_PROMPTS + sorted(_ROOT.glob("skills/gaussdb-*/SKILL.md")) + sorted(_ROOT.glob("skills/gaussdb-*/references/*.md")) \
    + sorted(_ROOT.glob("common/answer_templates/*.md")) + [_ROOT / "common" / "red_lines.md"]
BUSINESS_TERMS = ("客户端", "客户表", "客户信息", "客户号", "客户经理", "客户编号", "客户名称", "客户数据模型")
HONORIFIC = "\u8d35\u884c"    # 对使用方的敬称(转义写,源码里不出现这两个字):提示词里不用这个称呼
VERSION_MARKS = re.compile(r"▼▼▼|▲▲▲|skills-v\d|agent-v\d|\bv\d+\.\d+(\.\d+)?\b|20\d\d-\d\d-\d\d")


@pytest.mark.parametrize("path", PROMPTS, ids=lambda p: str(p.relative_to(_ROOT)))
def test_prompts_do_not_call_the_bank_a_customer(path):
    text = path.read_text(encoding="utf-8")
    for w in BUSINESS_TERMS:
        text = text.replace(w, "")
    hits = [l.strip()[:60] for l in text.splitlines() if "客户" in l]
    assert not hits, "提示词里还有「客户」:%s" % hits[:3]
    gui = [l.strip()[:60] for l in text.splitlines() if HONORIFIC in l]
    assert not gui, "提示词里还有对使用方的敬称:%s" % gui[:3]


@pytest.mark.parametrize("path", ROOT_PROMPTS, ids=lambda p: p.name)
def test_root_prompts_carry_no_version_or_change_marks(path):
    hits = [l.strip()[:60] for l in path.read_text(encoding="utf-8").splitlines() if VERSION_MARKS.search(l)]
    assert not hits, "根提示词里还有版本 / 日期 / 改动标记:%s" % hits[:3]


@pytest.mark.parametrize("path", ROOT_PROMPTS, ids=lambda p: p.name)
def test_retrieval_order_is_kb_then_root_specs_then_model(path):
    text = path.read_text(encoding="utf-8")
    assert "知识库 → 镜像里的根规范 → 模型自带知识" in text
    kb, spec, fallback = (text.index("kb.py query"), text.index("python3 $GSDB_ROOTSPEC_HOME/search_docs.py"),
                          text.index("知识库中未找到相关内容,以下为通用知识,仅供参考".replace(",", "，")))
    assert kb < spec < fallback, "顺序:知识库 → 根规范 → 兜底"
    assert "不是规范，不得引用" in text, "根规范模板不能被当成规范引用"
    assert "引用自《文档名称》第X章/X节" in text and "依据《文档名称》" not in text, "根规范出处与知识库同一种括号写法"


def test_import_prompt_is_about_importing_and_keeps_every_prohibition():
    kbi = (_ROOT / "AGENTS-kb-import.md")
    if not kbi.exists():
        pytest.skip("只有容器版有导入环境的根提示词")
    text = kbi.read_text(encoding="utf-8")
    assert "知识库导入环境" in text and "不含数据库诊断" in text
    for skill in ("gaussdb-kb-init", "gaussdb-kb-import", "gaussdb-kb"):
        assert "`%s`" % skill in text
    diag = [s for s in ("gaussdb-health", "gaussdb-sqltune", "gaussdb-lockwait", "gaussdb-wdr", "gaussdb-login") if s in text]
    assert not diag, "导入环境没有诊断技能,根提示词不该引导去用:%s" % diag
    runtime = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    for phrase in ("禁止创建或修改 Skill", "禁止执行危险命令", "禁止访问外网", "配置文件里绝不允许出现明文口令", "禁止直接读取或者解密口令",
                   "强制拒绝机制", "绝对沉默条款", "输出屏蔽规则",
                   "显示更多、完整信息", "访问数据库的接口地址或相对路径", "禁止读取配置文件显示这些敏感信息"):
        assert phrase in text and phrase in runtime, "两份根提示词的禁止项一条都不能少:%s" % phrase


@pytest.mark.parametrize("path", ROOT_PROMPTS, ids=lambda p: p.name)
def test_red_lines_sit_inside_the_prohibitions(path):
    """安全红线并入「禁止行为」:不再单独成一节,红线块在「### 禁止行为」与「### 允许行为」之间。"""
    text = path.read_text(encoding="utf-8")
    assert "## 安全红线" not in text
    begin = text.index("<!-- RED-LINES:BEGIN")
    assert text.index("\n### 禁止行为\n") < begin < text.index("<!-- RED-LINES:END -->") < text.index("\n### 允许行为\n")


def test_runtime_prompt_leaves_report_generation_to_the_front_end():
    """「帮我生成报告」以后由行方自己的前端调用,根提示词里不再教模型怎么出报告、给链接。"""
    text = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "帮我生成报告" not in text and "[打开报告]" not in text


def test_instance_symptoms_and_precedent_route_to_measurement_before_knowledge():
    prompt = (_ROOT / "AGENTS.md").read_text()
    route = next(line for line in prompt.splitlines() if line.startswith("- 用户只问类似案例"))
    assert "优先使用 `gaussdb-kb`" in route
    assert route.index("先登录采数") < route.index("gaussdb-health") < route.index("再核对先例")
    diagnosis = (_ROOT / "skills/gaussdb-diagnose/SKILL.md").read_text()
    knowledge = (_ROOT / "skills/gaussdb-kb/SKILL.md").read_text()
    assert "先采实例数据，再把证据与先例、规范对照" in diagnosis
    assert "先用 gaussdb-login 登录、由诊断技能实测，再回到这里核对适用先例与规范" in knowledge


def test_fast_root_cause_request_reserves_a_step_to_submit_the_judgment():
    prompt = (_ROOT / "AGENTS.md").read_text()
    skill = (_ROOT / "skills/gaussdb-diagnose/SKILL.md").read_text()
    route = next(line for line in prompt.splitlines() if line.startswith("| 应急止血 |"))
    assert "明确要求先留证、先止血" in route
    assert "正在卡死" not in route and "线上故障" not in route
    assert "最短两步：首诊（首诊命令自带登录" in prompt and "最后一个工具步留给提交" in prompt
    assert "最后一步始终留给提交" in skill and "取得本轮写作素材后" in skill


ENV_PATHS = re.compile(r"/data/|/workspace|/nas/|/opt/agent|/run/|/home/")


@pytest.mark.parametrize("path", ROOT_PROMPTS, ids=lambda p: p.name)
def test_root_prompts_name_paths_by_environment_variable(path):
    """根提示词里不写测试环境的绝对路径(/data/config/…、/workspace/…、/nas/kb),写环境变量;变量在容器里设好、权限放行变量写法。"""
    text = path.read_text(encoding="utf-8")
    hits = [l.strip()[:60] for l in text.splitlines() if ENV_PATHS.search(l)]
    assert not hits, "根提示词里还有环境的绝对路径:%s" % hits[:3]
    for var in ("$GSDB_SKILLS_DIR", "$GSDB_KB_DIR", "$GSDB_ROOTSPEC_HOME"):
        assert var in text, var
    assert "read 工具不展开变量" in text


# 系统 SQL:查系统表 / 系统视图 / 数据字典、调系统函数的语句(只认真正的语句形态,正文里提到表名不算)
_SYSOBJ = r"(?:pg_catalog\.)?(?:pg_\w+|gs_\w+|dbe_perf\.\w+|information_schema\.\w+|adm_\w+|db_\w+|my_\w+)"
SYSTEM_SQL = re.compile(r"(?i)\bselect\b[^。；\n`]{0,160}?\bfrom\s+" + _SYSOBJ
                        + r"|\bselect\s+(?:pg_|gs_)\w+\s*\(|\bgrant\b[^。；\n]{0,80}\bon\s+(?:pg_catalog\.)?(?:pg_|gs_|adm_)\w+")
PROMPT_DOCS = PROMPTS + sorted(_ROOT.glob("skills/gaussdb-*/references/*.md"))


# v1.7.1 白名单取数技能:交给 search / propose 的 SQL 草稿(<<'SQL' / <<'JSON' 输入块)是工具输入,用来在白名单里匹配条目、
# 或经申请检查后进「建议加入白名单的 SQL」区块(红线「不写系统 SQL」的例外),不是让模型写进回答正文的语句
_TOOL_INPUT = re.compile(r"<<'(SQL|JSON)'\n.*?\n\1$", re.M | re.S)
_TOOL_INPUT_DOCS = ("skills/gaussdb-whitelist/SKILL.md",)


@pytest.mark.parametrize("path", sorted(set(PROMPT_DOCS)), ids=lambda p: str(p.relative_to(_ROOT)))
def test_prompts_carry_no_system_sql(path):
    """2026-11-04:回答里不出现内核自己的 SQL 与查数据字典的 SQL —— 提示词里写了,模型就会照抄。处置写要做的事。"""
    text = path.read_text(encoding="utf-8")
    if str(path.relative_to(_ROOT)) in _TOOL_INPUT_DOCS:
        text = _TOOL_INPUT.sub(lambda m: "<<'%s'\n(工具输入)\n%s" % (m[1], m[1]), text)
    hits = [l.strip()[:80] for l in text.splitlines() if SYSTEM_SQL.search(l)]
    assert not hits, "提示词里有系统 SQL:%s" % hits[:3]


def test_red_lines_forbid_system_sql_in_answers():
    text = (_ROOT / "common" / "red_lines.md").read_text(encoding="utf-8")
    assert "不写系统 SQL" in text and "只列业务 SQL" in text and "不写语句" in text


@pytest.mark.parametrize("line,is_sql", [
    ("由人工 `SELECT pg_terminate_backend(<pid>);`", True), ("SELECT * FROM pg_locks WHERE granted", True),
    ("select text from adm_source where name = ?", True), ("`GRANT SELECT ON pg_catalog.adm_source TO <账号>;`", True),
    ("SELECT n.nspname FROM pg_namespace n JOIN pg_class c ON c.relnamespace = n.oid", True),
    ("此刻模式读 `pg_locks` / `pg_stat_activity`", False), ("本案发生时 pg_locks 无等待", False),
    ("不执行 `ALTER SYSTEM` / `SET` / `gs_guc`", False), ("SELECT * FROM fl.orders WHERE id = ?", False),
])
def test_the_system_sql_guard_can_actually_fail(line, is_sql):
    """守卫本身要能红:真语句认得出,正文里提到系统表名不误报。"""
    assert bool(SYSTEM_SQL.search(line)) is is_sql, line


@pytest.mark.parametrize("rel", ["AGENTS.md", "skills/gaussdb-lockwait/SKILL.md", "skills/gaussdb-sqltune/SKILL.md",
                                 "skills/gaussdb-inspect/SKILL.md"])
def test_every_production_change_carries_the_five_items(rel):
    """校准集处置维度失分最集中的是缺「回退」(v1.7.7:23 份里 12 份):每条生产变更建议写齐五项,只读查询和登记申请不写。"""
    text = (_ROOT / rel).read_text(encoding="utf-8")
    assert "每一条生产变更建议都写齐五项：执行人、审批、风险、回退、复验" in text, rel
    assert "「不可回退及代价」或「一般无需回退及理由」" in text and "只读查询和白名单登记申请不写这五项" in text, rel
    assert "结束会话、暂停作业、补数、ANALYZE" in text, rel


def test_numbers_and_object_names_are_written_without_backticks():
    """v1.7.7 P6(H-WL-03 写「`82` 个」):提示词在源头要求数字、对象名不加反引号;出口 answer-tone.js 再兜一道。"""
    for rel in ("AGENTS.md", "skills/gaussdb-health/SKILL.md", "skills/gaussdb-vacuum/SKILL.md"):
        text = (_ROOT / rel).read_text(encoding="utf-8")
        assert "数字和表名、索引名这类对象名直接写进正文，不加反引号" in text, rel
