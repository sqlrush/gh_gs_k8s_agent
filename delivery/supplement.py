"""生成交付包的「补充说明.md」:版本对应、包内容、依赖、环境变量、SQL 白名单、根规范约定、变更摘要。

内容全部来自交付清单(manifest.py)、交付包本身与测试仓库的提交记录;不写当前时间,同一来源提交生成的结果逐字相同。
"""
from __future__ import annotations

import pathlib
import re
from typing import Dict, List, Optional, Sequence


def skill_version(skill_md: pathlib.Path) -> str:
    m = re.search(r"^version:\s*([^\s#]+)", skill_md.read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else "-"


def _table(head: Sequence[str], rows: List[Sequence[str]]) -> List[str]:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |" for r in rows]
    return out


def _image_tag(ref: str, manifest) -> str:
    ref = re.sub(r"^skills-(v\d+\.\d+\.\d+)-r[1-9]\d*$", r"agent-\1", ref)
    return "%s-oc%s" % (ref, manifest.OPENCODE_VERSION) if ref.startswith("agent-v") else "(来源不是发布标签)"


def render(manifest, package: str, root: pathlib.Path, source: Dict[str, str], version: str,
           whitelist_diff: Optional[Dict[str, List[str]]], changes: Optional[List[str]],
           prev: Optional[Dict[str, str]]) -> str:
    pkg = manifest.PACKAGES[package]
    L = ["# 补充说明:%s(%s)%s" % (pkg["title"], package, version), ""]
    L += ["本包由测试仓库的发布标签经转化脚本 `delivery/transform.py` 自动生成,**不要手工修改**(下一次生成会覆盖;"
          "转化脚本发现手工改动会停下)。要改内容,改测试仓库再重新生成。", ""]
    L += ["## 1. 版本对应", ""]
    L += _table(("项", "值"), [
        ("交付版本", version),
        ("来源", "测试仓库 %s,标签 `%s`,提交 `%s`(%s)" % (source["repo"], source["ref"], source["commit"][:10], source["date"][:10])),
        ("对应镜像", "`%s:%s`" % (pkg["image"], _image_tag(source["ref"], manifest))),
        ("上一次交付", "`%s`(来源 `%s`)" % (prev["version"], prev["ref"]) if prev else "无(首次交付)"),
    ])
    L += ["", "## 2. 包内容", ""]
    L += ["- `AGENTS.md`:根提示词(%s)。" % pkg["agents_desc"]]
    common = sorted(p for p in (root / "common").rglob("*") if p.is_file())
    L += ["- `common/`:%d 个文件(各包共用的知识库库、连接层、报告存档等,加本包专用的模块)。" % len(common)]
    if pkg["whitelist"]:
        n = len(list((root / "scripts" / "registry").glob("*/*.yaml")))
        L += ["- `scripts/registry/`:技能运行时执行的 %d 条白名单脚本定义;`whitelist/`:给中间件团队导入的 DML。" % n]
    L += ["- `%s`:%s。" % (dst, desc) for _, dst, desc in pkg.get("extra", ())]
    L += ["- `skills/`:%d 个技能:" % len(pkg["skills"]), ""]
    L += _table(("技能", "版本"), [(s, skill_version(root / "skills" / s / "SKILL.md")) for s in pkg["skills"]])
    if package == "inspect":
        L += ["",
              "### 自建巡检镜像如何接入短回复",
              "",
              "**安装范围**　本版 `inspect` 包新增 `archiver/`，包含 8 个文件。使用标准 `gaussdb-agent-inspect` 镜像时已内置这些文件。自建镜像须同时更新同版技能、归档进程和网关。自建环境原有的 `archive_once.py` 不属于标准发布文件，升级前保留现场副本并核对其调用关系，避免两个写入程序重复归档。",
              "",
              "1. 按[标准镜像构建文件](https://github.com/sqlrush/gh_gs_k8s_agent/blob/agent-v1.7.6/docker/Dockerfile#L140-L167)保留巡检角色、只读权限和收尾插件。将 `archiver/` 内两个 Python 入口文件与完整的 `inspectlib/` 一并复制到 `/opt/agent/`。它们与 `skills/` 分开安装。`GSDB_SKILLS_DIR` 应指向可同时找到 `common/` 和 `gaussdb-inspect/` 等技能目录的安装位置。",
              "2. 对照[标准启动脚本](https://github.com/sqlrush/gh_gs_k8s_agent/blob/agent-v1.7.6/docker/entrypoint.sh#L46-L90)启动 OpenCode、归档进程和网关。三个进程共享同一巡检工作目录、会话和服务端认证配置。将 `INSPECT_NAS` 指向可写的 NAS 挂载目录，默认 `/nas/inspect`。不要把密码写入镜像。OpenCode 的 4096 和归档接口的 4093 仅监听本机。业务后端通过受保护的 4097 网关接入。",
              "3. 用新会话验收。完整 `report.md` 含单独一行 `#################`。其后的两行须与 4097 返回的 `parts[0].text` 逐字一致。第一行展示一至两句总结，第二行保留完整 `inspect-status`。只有技能文件更新或直接访问 4096 时，仍可能读到全文。归档暂不可用时在原会话重试，禁止回退到读取原始回复。",
              "",
              "[交付手册与接口示例](https://sqlrush.github.io/gh_gs_k8s_agent/delivery-v1.7.6/)",
              ]
    L += ["", "### 独立环境安装技能加载插件", "",
          "在专用 GaussDB OpenCode 服务上，从本包根目录执行以下命令。已使用同版技能目录时，只需增加这一个文件。"
          "插件目录与 skills 目录同级。保留已有配置、会话、知识库和白名单。", "",
          "```sh", "install -d /workspace/.opencode/plugins",
          "install -m 0644 plugins/gaussdb-skill.js /workspace/.opencode/plugins/gaussdb-skill.js",
          "export GSDB_SKILLS_DIR=/workspace/.opencode/skills", "```", "",
          "将以上环境变量写入服务的启动配置，重启对应 OpenCode 服务后新建会话。"
          "使用其他技能目录时将变量改为实际绝对路径。若未启用项目插件发现，可在现有 opencode.json 的 plugin 数组中追加 "
          "`file:///workspace/.opencode/plugins/gaussdb-skill.js`，两种加载方式选一种。", "",
          "插件保留 skill 权限检查，只加载已安装的 gaussdb-* 技能，并关闭内置 grep 和 glob。"
          "完整 runtime 和 inspect 镜像已由 tool-scope 注册加载器，无需重复安装。", "",
          "验证时调用 `skill` 加载 " + ("`gaussdb-kb-import`" if package == "kbimport" else
          "`gaussdb-inspect`" if package == "inspect" else "`gaussdb-login` 和 `gaussdb-diagnose`") +
          "。工具应直接返回技能正文，不出现 `ripgrep execution failed`。回退时撤销本次插件安装和相应配置，再重启服务。", ""]
    L += ["", "首次部署时，`common/`%s与 `skills/` 下的各个技能目录放进 opencode 的技能目录(镜像里是 "
          "`/opt/agent/config/opencode/skills/`,技能直接在这一层,不再套 `skills/`),`AGENTS.md` 放进 opencode 的配置目录"
          "(镜像里是 `/opt/agent/config/opencode/`)。" % ("、`scripts/`" if pkg["whitelist"] else ""), ""]
    # 2026-11-17 现场:只放了 common/ 与技能目录、漏了 scripts/,又没设 GSDB_SKILLS_DIR —— 部署自检读不到脚本定义中途退出,
    # 补充说明里的命令照抄也找不到文件。两条都写成必做项
    must = ["**`GSDB_SKILLS_DIR` 必须设置**:在启动 opencode 的环境里设成技能目录(例如 `export GSDB_SKILLS_DIR=/workspace/.opencode/skills`)。"
            "根提示词里的命令、下面的自检与耗时统计都按它找脚本;没设时照抄命令会提示找不到文件。"]
    if pkg["whitelist"]:
        must.insert(0, "**`scripts/` 必须和 `common/` 一起放**:放在技能目录下、与 `common/` 同一层(`$GSDB_SKILLS_DIR/scripts/registry/`)。"
                       "平时问答不读它(技能按脚本名调中间件),但部署自检要拿它和中间件登记的清单比对;漏了,"
                       "自检的「白名单」「白名单切库标注」两项会标「无法比对」。")
    L += ["- " + m for m in must] + [""]
    # 2026-11-06 本行升级:GSDB_HOME 不设时就是技能目录下的 common/,本地配置与会话都在里面,整包覆盖会把配置冲掉
    L += ["**升级时保留本地状态**:`GSDB_HOME` 不设时就是技能目录下的 `common/`,里面的 `config.yaml`(连接方式、中间件地址)、"
          "`credentials/`、`sessions/` 是本地状态。覆盖前先备份 `common/config.yaml`,覆盖后还原(包里的 `common/config.yaml` "
          "只是模板);`credentials/`、`sessions/` 包里没有,不受影响。换完新开对话:旧对话里读进来的还是旧版技能说明。", ""]
    if "gaussdb-login" in pkg["skills"]:
        # 2026-11-08 本行测试报告:一半的「失败」是环境问题(新包没装进运行目录、白名单没导全、受限账号、监控开关),
        # 用到时才以 HTTP 400 冒出来;装完先自检,一次查清、并写明找谁
        L += ["**装完先自检**:登录任一实例后运行 `python3 $GSDB_SKILLS_DIR/gaussdb-login/scripts/selfcheck.py --session <句柄>`"
              "(或在对话里说「做一次部署自检」)。它核对技能包版本、`GSDB_SKILLS_DIR`、知识库目录、白名单是否导全、白名单切库标注、"
              "白名单取数(清单带不带 SQL 正文、可执行与不予执行的条目数、宽口径条目包导入情况)、"
              "是否切到了业务库、关键脚本能否执行(含执行账号权限)、数据库监控开关,逐项给出结论和「找谁」;某一项查不了只标这一项,其余照常查完。登录表格里的「技能包」一行"
              "显示正在运行的版本,与本包版本对不上说明新包没装进技能目录。", ""]
    if (root / "common" / "compat.py").is_file() and "gaussdb-login" in pkg["skills"]:
        # 2026-11-20 现场:M 兼容业务库上 15 条脚本报错。v1.5.1 起识别兼容模式;我方没有 M 兼容库可测,现场试跑一次发回核对
        L += ["**业务库是 M 兼容模式(sql_compatibility='M')的**(v1.5.1 起):登录输出有「兼容模式」一行;导完本版白名单增量后显示 "
              "M(MySQL 兼容),没导时显示「未知」并按 A 兼容处理。部署自检加 `--m-trial`:"
              "`python3 $GSDB_SKILLS_DIR/gaussdb-login/scripts/selfcheck.py --session <句柄> --m-trial`,把在业务库执行的 42 条脚本"
              "用安全参数(不存在的对象名、`SELECT 1` 的估算计划)各试跑一次,只读,逐条列通过 / 报错;v1.5.2 起还检查取回来的值,"
              "中间件把哪一列转坏成 `[B@…`(原值丢失)会逐列列出 —— 把整份输出发给我方核对。"
              "M 库没有 ADM_SOURCE 视图,存储过程源码的 ADM_SOURCE 兜底在 M 库上自动不用;内存分析的实时 WLM 一层需要 DBA 给执行账号授权"
              "(一般为监控管理员或系统管理员),没授权时改从 SQL 执行历史取。", ""]
    if (root / "common" / "timing" / "cli.py").is_file():
        # 2026-11-16 现场反馈一次交互十几分钟:每一步的用时由脚本统计出来,不调模型、不改提示词
        L += ["**看每次交互慢在哪**(v1.4.14 起):在智能体所在的机器 / 容器里运行 "
              "`python3 $GSDB_SKILLS_DIR/common/timing/cli.py --last 3 --html /tmp/耗时报告.html`,"
              "(没设 `GSDB_SKILLS_DIR` 时写完整路径,例如 `python3 /workspace/.opencode/skills/common/timing/cli.py --last 3 --html /tmp/耗时报告.html`),"
              "按「提问 → 每一轮模型调用 → 等首字 / 思考与输出 / 工具(其中 GRMP 与数据库)/ 空档」统计用时并写出慢在哪;"
              "`--list` 列出最近的提问,`--since` / `--until` 按时间段取,`--text` 出文本版。纯脚本统计,不调模型、不联网、不改任何数据。"
              "默认是摘要版(只有时间、技能与脚本名、token 数);加 `--detail` 带思考原文、命令参数与工具输出(令牌、会话句柄、IP 自动遮掉),只在内部查看。"
              "GRMP 每次调用的用时由技能自动记在技能状态目录的 `logs/grmp-timing.log`(只有时间、脚本名与行数,不含参数值与结果)。", ""]
    L += _deps(manifest, package)
    L += _env(manifest, package)
    if pkg["whitelist"]:
        L += _whitelist(root, whitelist_diff)
    L += ["## %d. 根规范目录约定" % (6 if pkg["whitelist"] else 5), "", manifest.ROOTSPEC, ""]
    L += ["## %d. 变更摘要" % (7 if pkg["whitelist"] else 6), ""]
    if changes is None:
        L += ["首次交付,无上一版可比。", ""]
    elif not changes:
        L += ["与上一次交付相比,本包涉及的代码没有提交。", ""]
    else:
        L += ["测试仓库里 `%s..%s` 之间涉及本包的提交:" % (prev["ref"], source["ref"]), ""]
        L += ["- " + c for c in changes] + [""]
    return "\n".join(L).rstrip("\n") + "\n"


def _deps(manifest, package: str) -> List[str]:
    L = ["## 3. 依赖", "", "- Python:%s" % manifest.PYTHON, ""]
    L += _table(("Python 包", "版本", "用途"), [(k, v[0], v[1]) for k, v in manifest.PY_DEPS.items() if package in v[2]])
    L += [""]
    L += _table(("程序", "用途"), [(k, v[0]) for k, v in manifest.SYS_DEPS.items() if package in v[1]])
    return L + [""]


def _env(manifest, package: str) -> List[str]:
    rows = [(k, v[1], v[2]) for k, v in sorted(manifest.ENV.items()) if package in v[0]]
    return ["## 4. 环境变量", ""] + _table(("变量", "必填", "说明"), rows) + [""]


def _adhoc_note(root: pathlib.Path, deltas: List[str]) -> List[str]:
    """宽口径条目(v1.7.1,scripts/registry/adhoc/):白名单通用取数技能按需调用,可选导入。包里没有就不写。"""
    names = sorted("adhoc." + p.stem for p in (root / "scripts" / "registry" / "adhoc").glob("*.yaml"))
    if not names:
        return []
    dml = {d: (root / "whitelist" / d).read_text(encoding="utf-8") for d in deltas}
    owner = [d for d in deltas if "'%s'" % names[0] in dml[d]]
    where = "在 `%s` 里新增" % owner[0] if owner else "在全量里"
    return ["其中宽口径只读条目 %d 条(`adhoc.*`,每条是一张系统视图 + 行数上限,由白名单取数技能 gaussdb-whitelist 按需调用,"
            "取回后在本地筛选汇总),%s:**可选导入**,可以只导其中一部分;不导入不影响诊断技能与白名单申请,"
            "部署自检的「宽口径条目包」一项会点名没导的几条。" % (len(names), where), ""]


def _whitelist(root: pathlib.Path, diff: Optional[Dict[str, List[str]]]) -> List[str]:
    dml = (root / "whitelist" / "scripts.sql").read_text(encoding="utf-8")
    total = len(re.findall(r"^INSERT INTO", dml, re.M))
    deltas = sorted(p.name for p in (root / "whitelist").glob("scripts-delta-*.sql"))
    L = ["## 5. SQL 白名单", "",
         "全部是只读查询,只访问系统视图与系统表。全量 `whitelist/scripts.sql` 共 %d 条(第一次部署导这一份);" % total,
         "升级按顺序导增量:%s。逐条的用途、参数与 SQL 全文见 `whitelist/白名单脚本清单.md`;每份增量文件末尾有导入后自检。" % "、".join(deltas), ""]
    api = root / "whitelist" / "scripts-api.sql"
    if api.is_file():   # v1.7.0:管控 API 登记与 SQL 脚本进同一张表,单独成一份文件,现场 GRMP 支持管控 API 转发后再导
        n = len(re.findall(r"^INSERT INTO", api.read_text(encoding="utf-8"), re.M))
        L += ["管控 API 登记 `whitelist/scripts-api.sql` 共 %d 条(script_type = API,全部只读查询):现场 GRMP 支持管控 API 转发后整份导入一次。"
              "没导时技能照常工作,库外数据一项标「本环境未开通」,不影响库内取证。" % n, ""]
    L += _adhoc_note(root, deltas)
    if diff is None:
        L += ["相对上一次交付:首次交付。", ""]
    else:
        parts = ["%s %d 条%s" % (k, len(v), (":" + "、".join("`%s`" % x for x in v)) if v else "")
                 for k, v in (("新增", diff["added"]), ("删除", diff["removed"]), ("正文变更", diff["changed"]))]
        L += ["相对上一次交付:" + ";".join(parts) + "。", ""]
    return L
