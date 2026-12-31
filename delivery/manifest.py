"""交付清单:测试仓库(本仓库)转成各个交付包时,**选哪些文件**——按清单选,不是按排除法。

三个交付包,对应三个镜像:
  diag      诊断技能包      runtime 镜像    诊断技能(含 v1.7.1 白名单取数 gaussdb-whitelist) + gaussdb-kb(只读查询)
                                            + SQL 白名单(含宽口径条目 registry/adhoc/)与管控 API 登记
  kbimport  知识库导入技能包 kb-import 镜像  gaussdb-kb-import + gaussdb-kb-init + gaussdb-kb
  inspect   巡检技能包      inspect 镜像    诊断包的全部内容 + gaussdb-inspect(巡检编排入口),根提示词换成巡检的(v1.7.0)

common 只有一份(agent/common/),每个文件在这里标明归属(哪些包带哪些归属见 PACKAGES 的 common):
  shared    所有包都带(知识库库 kb/、连接层、报告存档、发现与审计……)
  diag      诊断包与巡检包带(中间件客户端 grmp/、管控 API 适配 mgmt/、巡检编排 inspect/、SQL 分析……)
  kbimport  只有导入包带(入库、网页剪藏、PDF 分页、图片转换……)
新增 common 文件必须在这里登记,守卫测试(delivery/tests/)会核对:每个文件恰好一个归属;shared 不依赖只属于
某一个包的模块;每个技能的依赖都落在本包范围内。

**连接层(config / credential / db / backends / session)在 shared 里**:common/__init__.py 统一导出
common.find、common.DBError 等名字,所有技能都从这里取。导入包带着这几个文件,但不连库(没有白名单、不装 gaussdb-login)。

只用标准库:转化脚本在交付执行人的机器上只需要 git + Python 3.9+。
"""

FORMAT = 1                  # 清单格式版本;转化脚本读取标签里的清单,格式对不上就停

TEST_REPO = "gh_agent_k8s"  # 测试仓库(写进补充说明与 .delivery.json)
SOURCE_ROOT = "agent"       # 技能代码在测试仓库里的位置

# 装配前在完整源码上跑的核对(工作目录 agent/,{agent} 换成它的绝对路径):注入到各 SKILL.md / AGENTS.md 的
# 红线、回答模板、知识库契约必须与正文一致;各技能内部模块的守卫薄壳与 common/notentry.py 一致(v1.6.1)。
# 交付包里不带这些工具,所以只能在裁剪前核对。
PRECHECKS = (
    ("红线注入", ("tools/inject_red_lines.py", "--check", "--root", "{agent}")),
    ("回答模板注入", ("tools/inject_answer_templates.py", "--check", "--root", "{agent}")),
    ("知识库契约注入", ("skills/gaussdb-kb-import/scripts/kb.py", "contract", "--skills-dir", "{agent}/skills")),
    ("内部模块守卫", ("tools/inject_notentry.py", "--check", "--root", "{agent}")),
)
WHITELIST_DIR = "docs/delivery"   # 给中间件团队的白名单 DML(全量 + 历次增量 + 清单),在测试仓库根下

# 技能与 common 之外随包带的文件:(测试仓库里的位置, 交付包里的位置, 补充说明里的一句话)
# 根规范检索脚本:两份根提示词都执行 $GSDB_ROOTSPEC_HOME/search_docs.py(镜像里在 /workspace/),自建环境也要有
ROOTSPEC_SCRIPT = ("docker/search_docs.py", "rootspec/search_docs.py",
                   "根规范检索脚本,放到 `$GSDB_ROOTSPEC_HOME/` 下(见「根规范目录约定」)")

SKILL_PLUGIN = ("docker/opencode-plugins/packaged-skill.js", "plugins/gaussdb-skill.js",
                "独立环境的 OpenCode 技能加载插件，直接读取 SKILL.md，无需安装 rg")

# 独立巡检包随标准镜像交付同一份归档和短消息实现。
INSPECT_ARCHIVER = tuple(
    ("docker/" + filename, "archiver/" + filename, purpose)
    for filename, purpose in (
        ("inspect_archiver.py", "巡检归档进程，负责收尾、落盘和补发"),
        ("inspectgw.py", "巡检网关，4097 只对外返回已归档的总结与状态行"),
        ("inspectlib/__init__.py", "巡检共享模块入口"),
        ("inspectlib/assemble.py", "组装完整报告和元数据"),
        ("inspectlib/brief.py", "生成总结、分界线并校验对外格式"),
        ("inspectlib/nudge.py", "处理未完成的巡检"),
        ("inspectlib/ocapi.py", "本机 OpenCode 会话接口"),
        ("inspectlib/publish.py", "写入 NAS 与失败补发"),
    )
)

# 转化脚本从标签里取哪些路径(git archive);delivery/ 本身总是先取
EXTRACT = ("agent", "delivery", WHITELIST_DIR, ROOTSPEC_SCRIPT[0], SKILL_PLUGIN[0]) + tuple(
    src for src, _, _ in INSPECT_ARCHIVER
)

DIAG_SKILLS = (
    "gaussdb-changes", "gaussdb-config", "gaussdb-diagnose", "gaussdb-explain", "gaussdb-health", "gaussdb-kb",
    "gaussdb-lockwait", "gaussdb-login", "gaussdb-logparse", "gaussdb-memanalyze", "gaussdb-procinfo",
    "gaussdb-proctune", "gaussdb-slowsql", "gaussdb-sqlfetch", "gaussdb-sqlreview", "gaussdb-sqltune",
    "gaussdb-topproc", "gaussdb-topsql", "gaussdb-vacuum", "gaussdb-waitevent", "gaussdb-wdr",
    "gaussdb-whitelist",      # v1.7.1 白名单通用取数与 SQL 申请
)
KBIMPORT_SKILLS = ("gaussdb-kb", "gaussdb-kb-import", "gaussdb-kb-init")
# 巡检镜像建在 runtime 之上(docker/Dockerfile 的 inspect 段):诊断技能照带,多一个巡检编排入口。
# gaussdb-whitelist 随包带,巡检默认不放行(GSDB_WL_INSPECT=off:不加载技能、执行入口拒绝;propose 时只许申请与自检)
INSPECT_SKILLS = DIAG_SKILLS + ("gaussdb-inspect",)

PACKAGES = {
    "diag": {
        "title": "诊断技能包",
        "image": "gaussdb-agent-runtime",
        "skills": DIAG_SKILLS,
        "agents_md": "AGENTS.md",                 # 相对 agent/;交付包里都叫 AGENTS.md
        "agents_desc": "诊断环境",
        "common": ("shared", "diag"),             # 带哪些归属的 common 文件(见 COMMON)
        "whitelist": True,
        "extra": (ROOTSPEC_SCRIPT, SKILL_PLUGIN),
    },
    "kbimport": {
        "title": "知识库导入技能包",
        "image": "gaussdb-agent-kb-import",
        "skills": KBIMPORT_SKILLS,
        "agents_md": "AGENTS-kb-import.md",
        "agents_desc": "知识库导入环境,由测试仓库的 AGENTS-kb-import.md 改名",
        "common": ("shared", "kbimport"),
        "whitelist": False,                       # 导入不连库,不带白名单
        "extra": (ROOTSPEC_SCRIPT, SKILL_PLUGIN),
    },
    "inspect": {
        "title": "巡检技能包",
        "image": "gaussdb-agent-inspect",
        "skills": INSPECT_SKILLS,
        "agents_md": "AGENTS-inspect.md",
        "agents_desc": "巡检环境:只读、不反问,由测试仓库的 AGENTS-inspect.md 改名",
        "common": ("shared", "diag"),             # common 与诊断包完全相同,巡检编排 inspect/ 本来就是公共的
        "whitelist": True,
        "extra": (SKILL_PLUGIN,) + INSPECT_ARCHIVER,                 # 巡检的根提示词不检索根规范(只读取证 + 写报告),不带检索脚本
    },
}

# 技能目录里**不进交付**的子目录:测试与演示数据(运行时不读,守卫测试核对)
SKILL_EXCLUDE_DIRS = ("testdata", "tests", "__pycache__")

# common/ 下每个文件的归属(相对 agent/common/;目录写法 "x/*" 表示该目录下全部文件)
COMMON = {
    "shared": (
        "__init__.py", "audit.py", "compat.py", "config.py", "credential.py", "credential_cli.py", "db.py", "finding.py",
        "cli.py", "io_util.py", "reports.py", "session.py", "version.py", "VERSION",
        "backends/__init__.py", "backends/base.py", "backends/gsql_backend.py", "backends/gsql_protocol.py",
        "backends/psycopg2_backend.py",
        "kb/__init__.py", "kb/atomic.py", "kb/bm25.py", "kb/cases.py", "kb/catalog.py", "kb/chmdoc.py",
        "kb/citestyle.py", "kb/config.py", "kb/defect_match.py", "kb/defect_path.py", "kb/docindex.py", "kb/docnav.py",
        "kb/docset.py",
        "kb/docsplit.py", "kb/embed.py", "kb/env_weight.py", "kb/extract.py", "kb/feature_recall.py", "kb/graphfiles.py", "kb/htmldoc.py",
        "kb/inbox.py", "kb/indexer.py",
        "kb/layers.py", "kb/lock.py", "kb/query.py", "kb/redact.py", "kb/render.py", "kb/rulesfile.py", "kb/store.py", "kb/store_files.py",
        "kb/store_graph.py", "kb/store_sqlite.py", "kb/supersede.py", "kb/syncadmin.py", "kb/synccheck.py", "kb/syncstatus.py", "kb/text.py",
        "kb/topics.py",
        "kb/types.py", "kb/versions.py",
        # 内部模块守卫的说明正文(v1.6.1):各包的技能 scripts/notentry.py 薄壳都按路径加载它,只用标准库
        "notentry.py",
        # 非代码:配置样例、红线与回答模板的正文(已注入各 SKILL.md / AGENTS.md,正文随包留一份供核对)
        "config.yaml", "config.example.yaml", "red_lines.md", "answer_templates/*",
    ),
    "diag": (
        "access.py", "action_risk.py", "catalog_scope.py", "exec_db.py", "explain_actual.py",
        "finding_triage.py", "guc_policy.py", "histchain.py",
        "indexorder.py", "kbsection.py", "kernel_funcs.py",
        "runclock.py", "statsrows.py",     # sqltune / explain 共用:在途语句已运行时长、统计行数少估的判定(v1.6.2)
        "limits.py", "lockmodes.py", "output_split.py", "plankind.py", "plantree.py", "proc_locate.py", "proc_source.py", "proccall.py", "procname.py",
        "rewrite_cost.py", "rewritediff.py",
        "schema_infer.py", "search_path.py", "sql_execution.py", "sqlpair.py",
        "spillnote.py", "sqlnotfound.py", "sqlqualify.py", "sqlrefs.py", "sysdict.py", "sysobjects.py",
        "syssql.py", "timeline.py", "timewin.py", "windata.py",
        "role_settings.py", "proc_next_steps.py", "proc_runtime.py", "proc_runtime_md.py", "stats_trace.py", "change_hints.py", "reentry_guard.py",
        "emergency.py", "histpattern.py", "lockholder.py", "syscommit.py",
        "triage/__init__.py", "triage/assessment.py", "triage/budget.py", "triage/candidates.py", "triage/changes.py", "triage/compare.py", "triage/detail.py", "triage/dispatch.py",
        "triage/history.py", "triage/hist_xact.py", "triage/knowledge.py", "triage/lock_chain.py", "triage/pack.py", "triage/sql_delta.py", "triage/summary.py", "triage/time_model.py",
        "triage/compound.py", "triage/cpu_rank.py", "triage/replication.py", "triage/running_sql.py",
        "triage/runtime_plan.py", "triage/waiter_digest.py", "triage/reltime.py", "triage/winprobe.py", "triage/winsnap.py",
        "triage/potential.py", "triage/nextrec.py", "triage/follow_read.py", "triage/normal_metrics.py",
        "triage/pending.py", "triage/plan_actions.py", "triage/replay_conflict.py", "triage/vacuum_root.py",
        "triage/wait_event_delta.py", "triage/window_hint.py",
        "triage/conn_mix.py", "triage/lock_dup.py", "triage/session_mix.py", "triage/stats_skew.py", "triage/parse_time.py", "triage/compare_more.py", "triage/emergency_hot.py", "triage/obs_clock.py",
        "evidence/__init__.py", "evidence/action_policy.py", "evidence/deferred.py", "evidence/gate.py", "evidence/grounding.py", "evidence/kb_policy.py", "evidence/ledger.py", "evidence/lock_scope.py", "evidence/pack.py",
        "evidence/peer_review.py", "evidence/public_answer.py", "evidence/renderer.py", "evidence/report_sections.py", "evidence/schema.py", "evidence/corrections.py", "evidence/submission.py",
        "evidence/relayed_facts.py", "evidence/skillrec.py", "evidence/claim_support.py", "evidence/asked.py",
        # render 的写作回执只给素材摘要、整份输出按上限先裁旧案原文再裁计划明细(v1.7.8);待核先例找回模型写过的排除理由
        "evidence/writing_receipt.py", "evidence/precedent_note.py",
        # 巡检(v1.7.0):证据门的巡检档与巡检正文的写作规则;首诊按现象画像开关分项、知识库检索词
        "evidence/inspect_gate.py", "evidence/inspect_writing.py", "triage/kb_terms.py", "triage/switches.py",
        # 证据门(v1.7.0):数字核对拆出的 grounding_claims、参数变更作根因、参数回退核对、变更归因的参数结论
        "evidence/grounding_claims.py", "evidence/paramchange.py", "evidence/config_cause.py", "evidence/param_rollback.py",
        "evidence/config_attribution.py", "evidence/health_disposal.py", "evidence/status_material.py",
        "evidence/platform_action.py", "evidence/brief_prose.py", "evidence/dim_names.py",
        # 白名单取数(v1.7.1):申请记进台账与证据门核对、回答出口检查;白名单索引、匹配、只读判定、申请等在 wl/
        "evidence/wl_proposals.py", "evidence/wl_answer.py", "wl/*",
        # 读数口径(v1.7.2):写作素材里累计计数的起算时刻、分项对比等;累计计数列定义与白名单申请检查共用
        "evidence/readings.py", "cumulative.py",
        # 布尔取值就地译文(v1.7.3 rc9):白名单行摘要(skillrecord)与 run 回包表格(wl/render)共用
        "boolflag.py",
        # 首诊候选规则(v1.7.0):窗口对比里按天定时跑的语句不算新增;动态内存冲高时按会话内存认长语句;
        # 时段短于快照间隔时按分钟级序列找时段内的主导语句(已恢复的冲高)
        "triage/recurring.py", "triage/running_mem.py", "triage/window_sql.py",
        # 备库查询被恢复冲突取消(v1.7.2):首诊读相关参数记成实测;写作素材里这类现象的领域要点
        "triage/standby_cancel.py", "evidence/playbook.py", "evidence/row_guidance.py",
        # 此刻安静不能说明对象、数据、计划、报错类现象正常(v1.7.2):按原话现象分类
        "triage/quiet_scope.py",
        # 按本次实测补查知识库(v1.7.3 rc5):record 记完实测后,新出现的现象词带上原话再查一次,补进讲这个现象的先例
        "triage/kb_requery.py", "triage/kb_brief.py",
        # 实测里的现象词与下一步(v1.7.3 rc5):自治事务 / 定时作业 / 存储过程 / 条件里的自定义函数 → 取过程或函数体
        "triage/phenomena.py",
        # 参数差异缩到相邻两次快照(v1.7.3 rc10):gaussdb-changes 逐段比对 WDR 快照,记账按缩到的那一段对时间
        "triage/guc_narrow.py",
        # 执行计划条件里调用的自定义函数(v1.7.3 rc5):sqltune 的确定性发现与按实测补查共用
        "plan_udf.py",
        # 证据门的现成确证组合与缺口提示、上限用满的口径配对(v1.7.2 rc9);放行潜在根因前的一次升级提示(v1.7.3 rc8)
        "evidence/proof_combo.py", "evidence/saturation.py", "evidence/upgrade_hold.py",
        # 根因是语句、台账里还没有它的计划或调优记录时,退回提示点名先跑调优(v1.7.3 rc9)
        "evidence/sqltune_gap.py",
        # 收口时去掉没过核对的部分再核对,不把整份分析换成「还不能确定根因」(v1.7.8)
        "evidence/close_salvage.py",
        # 写明起止的时段读数按「与所问窗口有重叠」判时间吻合(v1.7.3 rc9)
        "evidence/period_match.py",
        # 确证条件引了取数概况行时说它不是读数;量级只引文字状态行时点名同一次取数的计数读数(v1.7.3 rc9)
        "evidence/condition_rows.py", "evidence/magnitude_hint.py",
        # 根因落在索引 / 约束状态上、台账里还没有现象语句的计划时,退回提示点名先取计划(v1.7.3 rc9)
        "evidence/plan_gap.py",
        # 单次类指标在两个不重叠时段各一条时,读数口径给前后并列对比和倍数(v1.7.3 rc9)
        "evidence/per_run.py",
        # 潜在根因「还差」一行去掉退回原话里写给提交者的内部用语(v1.7.3 rc9)
        "evidence/public_gaps.py",
        # 舍弃的处置没有正文时,素材不照抄序列化的原文(v1.7.3 rc9)
        "evidence/audit_text.py",
        # 确证根因的标题、应用视角与机理:不必逐字,数字对象出自所引实测、没说反即留,机理逐句核(v1.7.3 rc10)
        "evidence/root_wording.py",
        # 用户点名问到的读数单列进正文、事务内空闲相关参数现值;首诊见到事务中空闲就记两个超时(v1.7.2 rc10)
        "evidence/asked_readings.py", "evidence/idle_timeouts.py", "triage/idle_txn.py",
        # 与根因同一对象或同一现象、讲清机制的关键读数单列进正文(v1.7.3 rc5)
        "evidence/key_readings.py",
        # 首诊变更汇总里「未取数」、本轮已补取到的分项按补取的项数写进素材(v1.7.8)
        "evidence/change_refresh.py",
        # 判断点了名、或同一对象同一时刻已在所引读数里的实测不进「正文禁提」(v1.7.3 rc8)
        "evidence/excluded_named.py",
        # 「还不能确定根因」的兜底正文写成人话:最强的线索、方向与具体的下一步(v1.7.3,从 renderer 拆出)
        "evidence/degraded.py", "evidence/closing_facts.py", "evidence/login_context.py", "evidence/row_closure.py", "evidence/catalog_focus.py",
        # 已知缺陷归因的证据门与写法:登记且命中、版本在受影响范围、鉴别条件逐条有实测才放「确认是已知缺陷」(v1.7.3)
        "evidence/defect_claim.py", "evidence/defect_writing.py",
        # v1.7.7 WP2:缺口与台账交叉核对、潜在根因还差什么、读数口径、累计主次已确认、能查先查、给用户看的时点、
        # 版本知识进 SQL 静态检查与写作素材、生产变更五要素的通用要求、持久状态已确认
        "evidence/gap_audit.py", "evidence/missing_text.py", "evidence/reading_scope.py", "evidence/cumulative_scope.py",
        "evidence/condition_fields.py", "evidence/proof_fill.py", "evidence/probe_first.py", "evidence/db_clock_text.py",
        "evidence/action_defaults.py", "kb/version_facts.py", "evidence/persistent_state.py",
        # 先例要求采用的范围:台账里没有先例所属类别的读数、问题也没说到这一类时不要求采用(v1.7.7);
        # 自拟处置的字段别名(action / detail / tier / 字符串 risk / 自由文本执行方与审批)
        "evidence/precedent_scope.py", "evidence/action_fields.py",
        # 高频短事务排队与自治事务的首诊判读、定时作业会话的两步止血、绑定参数的通用计划提示、
        # 处置写法(具体语句 / 人工执行 / 先后顺序)与布尔列读法、重建索引的处置句按原句采用(v1.7.3)
        "triage/lock_hot.py", "triage/autonomous.py", "jobstop.py", "bindplan.py",
        "evidence/action_writing.py", "evidence/bool_columns.py", "evidence/index_rebuild.py",
        # 首诊自带登录、按问题类型当场执行的只读必查、截止收尾按台账逐条写读数与未查项、
        # 截止收尾的「处置方向（需人工执行）」(v1.7.7)
        "triage/autologin.py", "triage/closeout.py", "triage/must_check.py", "triage/must_check_run.py",
        "triage/stopgap.py",
        # 必查之后按台账现算的首诊提交块(现成确证组合给 confirmed 样例)与白名单「已执行，不要重跑」提示(v1.7.8)
        "triage/checked_submission.py",
        # 近期变更涉及的对象进首诊摘要;写入停了、维护或升级之后、没发版却变了这类问法在必查之前先取变更(v1.7.8)
        "triage/change_lead.py",
        # 证据门与写作素材(v1.7.7 WP2):给用户的时点按库钟写、缺口与台账交叉核对、能查先查、累计主次与读数口径、
        # 潜在根因按缺的确证条件写、版本知识进 SQL 静态检查与写作素材
        "evidence/condition_fields.py", "evidence/cumulative_scope.py", "evidence/db_clock_text.py", "evidence/gap_audit.py",
        "evidence/missing_text.py", "evidence/probe_first.py", "evidence/proof_fill.py", "evidence/reading_scope.py",
        "kb/version_facts.py",
        # 巡检编排与分析库(v1.7.0):与 runtime 共用(镜像里 runtime 也带,只是技能入口 gaussdb-inspect 只在巡检镜像)
        "inspect/*",
        # 管控 API 适配层(v1.7.0):库外数据(实例、拓扑、告警、监控、变更、备份……)按登记名经中间件取,两个诊断类包共用
        "mgmt/*",
        # 技能实测记进台账(v1.6.1,diagnose.py record):各技能一个解析器,整个目录归诊断包
        "skillrecord/*",
        "memory/__init__.py", "memory/exemptions.py", "memory/store.py",
        # 交互耗时报告(v1.4.14):运维在终端里运行,不是技能(模型看不到)
        "timing/__init__.py", "timing/analysis.py", "timing/cli.py", "timing/grmplog.py", "timing/mask.py",
        "timing/render.py", "timing/store.py", "timing/report.html",
        "sql.py",           # 已清空,但 13 个诊断技能按「common/sql.py 存在」定位 common 目录,不能删
        "grmp/__init__.py", "grmp/api_call.py", "grmp/api_entry.py", "grmp/api_registry.py", "grmp/client.py", "grmp/columns.py", "grmp/deltas.py", "grmp/errors.py", "grmp/hints.py",
        "grmp/ops_cache.py", "grmp/params.py", "grmp/paths.py", "grmp/placeholder.py", "grmp/proxy.py",
        "grmp/registry.py", "grmp/routing.py", "grmp/runner.py", "grmp/safe_call.py", "grmp/script.py",
        "grmp/serialize.py", "grmp/settings.py", "grmp/signing.py", "grmp/sm2.py", "grmp/sm3.py", "grmp/stale.py",
        "grmp/statement.py", "grmp/timing.py", "grmp/userid.py", "grmp/values.py",
        "env_profile/__init__.py", "env_profile/collector.py", "env_profile/expectations.py",
        "env_profile/parsers.py", "env_profile/schema.py", "env_profile/store.py", "env_profile/apps.py",
        "env_profile/jobs.py", "env_profile/tables.py", "env_profile/standby_map.py",
        "env_profile/node_name.py", "env_profile/standby_probe.py", "dbclock.py",
    ),
    "kbimport": (
        "kb/docset_pack.py", "kb/imgconv.py", "kb/ingest.py", "kb/initstd.py", "kb/pdfpages.py",
        "kb/webclip.py",
    ),
}

# ---------------------------------------------------------------- 补充说明的素材(守卫测试与代码 / Dockerfile 核对)

PYTHON = "3.12(镜像里的版本,测试都在 3.12 上跑;行内另建环境请用同一版本)"
OPENCODE_VERSION = "1.18.27"   # 与 docker/Dockerfile 的 ARG OPENCODE_VERSION 一致(守卫测试核对)

def _with_inspect(pkgs):
    """巡检包带着诊断包的全部代码与技能:诊断包要的依赖、读的变量,巡检包同样要。登记时只写 diag,由这里补上 inspect。"""
    return pkgs + ("inspect",) if "diag" in pkgs else pkgs


PY_DEPS = {   # 包名 → (版本要求, 用途, 哪些包要)
    "psycopg2-binary": ("==2.9.10", "数据库驱动(与 psycopg2 同一个模块名,有编译条件也可装 psycopg2==2.9.10)", ("diag", "kbimport")),
    "cryptography": (">=41", "口令的 AES-256-GCM 解密", ("diag", "kbimport")),
    "PyYAML": (">=6", "配置与白名单脚本定义的解析", ("diag", "kbimport")),
    "sqlite-vec": ("==0.1.9", "知识库向量检索(没装时只有关键词检索)", ("diag", "kbimport")),
    "pillow": ("==12.3.0", "照片 / 截图(HEIC、TIFF)转 JPEG 给模型看图", ("kbimport",)),
    "pillow-heif": ("==1.8.1", "pillow 读 HEIC", ("kbimport",)),
}

PY_DEPS = {k: (spec, use, _with_inspect(pkgs)) for k, (spec, use, pkgs) in PY_DEPS.items()}

SYS_DEPS = {  # 程序 → (用途, 哪些包要)
    "opencode " + OPENCODE_VERSION: ("智能体运行环境(版本与镜像一致)", ("diag", "kbimport")),
    "ripgrep (rg，可选)": ("仅其他原生文件搜索功能可能需要，随包插件加载技能不需要", ("diag", "kbimport")),
    "pdftotext / pdftoppm(poppler-utils)": ("PDF 抽文字、扫描件逐页渲染", ("kbimport",)),
    "7zz(7zip)": ("解 GaussDB 官方文档 CHM", ("kbimport",)),
    "gsql(可选)": ("只在直连模式(driver: gsql)用;走中间件不需要。可用 GDAA_GSQL 指定路径", ("diag",)),
}
SYS_DEPS = {k: (use, _with_inspect(pkgs)) for k, (use, pkgs) in SYS_DEPS.items()}

# 环境变量:名字 → (哪些包读, 必填, 说明)。守卫测试核对「交付代码里出现的变量名、提示词与技能文档里写的 $变量」
# 与这里一致,新增变量必须先登记。
ENV = {
    "GSDB_SKILLS_DIR": (("diag", "kbimport"), "必填", "技能目录(放 common/、scripts/ 与各技能的那一层);根提示词里的命令按它写。镜像里由启动脚本设为 opencode 的技能目录"),
    "GSDB_ROOTSPEC_HOME": (("diag", "kbimport"), "必填", "根规范目录:下面是 docs/(规范文档)与检索脚本 search_docs.py,见「根规范目录约定」。镜像里是 /workspace"),
    "ROOTSPEC_DIR": (("diag", "kbimport"), "否", "直接指定根规范文档目录(优先于 $GSDB_ROOTSPEC_HOME/docs/);一般不用设"),
    "GSDB_HOME": (("diag", "kbimport"), "否", "状态目录(连接配置、会话、加密口令)。不设时为 /workspace/.opencode/skills/common"),
    "GDAA_HOME": (("diag", "kbimport"), "否", "GSDB_HOME 的旧名,兼容保留"),
    "GSDB_PASSWORD": (("diag", "kbimport"), "否", "直连模式的数据库口令(优先于加密口令文件);走中间件不用"),
    "GDAA_PASSWORD": (("diag", "kbimport"), "否", "GSDB_PASSWORD 的旧名,兼容保留"),
    "GDAA_GSQL": (("diag", "kbimport"), "否", "gsql 程序路径,不设时按 PATH 找 gsql"),
    "GSDB_SESSION": (("diag", "kbimport"), "否", "登录会话句柄(gaussdb-login 给出;平台也可按人注入)"),
    "GSDB_SESSION_TTL_HOURS": (("diag", "kbimport"), "否", "登录会话有效期(小时),不设时 12"),
    "GSDB_USER_ID": (("diag", "kbimport"), "容器部署必填", "当前用户工号:审计、报告落款、剪藏批次归属"),
    "GSDB_REPORTS_DIR": (("diag", "kbimport"), "否", "报告存档目录;不设时不存档"),
    "GSDB_DASH_BASE_URL": (("diag", "kbimport"), "否", "报告页面的站点前缀(报告接口用);留空为相对地址"),
    "GSDB_KB_DIR": (("diag", "kbimport"), "否", "知识库目录;不设时为安装根下的 kb/(与 skills/ 同级)"),
    "GSDB_KB_INBOX": (("diag", "kbimport"), "否", "导入文件收件目录;不设时为 <知识库>/inbox/uploads"),
    "GSDB_KB_UPLOAD_PAGE": (("diag", "kbimport"), "否", "上传到收件目录的页面地址(容器部署由网关给导入环境设为 /kb-import/upload);"
                            "设了 kb.py health 才写出「上传入口」,只装技能包的环境不设"),
    "GSDB_KB_SYNC_STATUS": (("diag", "kbimport"), "否", "知识库同步的状态文件(只在鲲鹏沙箱部署,由沙箱启动器设置);"
                            "设了 kb.py health 才显示「知识库发布 / 同步」那一行"),
    "GSDB_KB_SYNC_REQUEST": (("diag", "kbimport"), "否", "kb.py sync-now 的请求文件(只在鲲鹏沙箱部署,由沙箱启动器设置);"
                             "后台同步只认「立即同步一次」"),
    "KB_PDF_MAX_PAGES": (("kbimport",), "否", "扫描件 PDF 一次最多渲染的页数,不设时 30"),
    "OPENCODE_CONFIG": (("diag", "kbimport"), "否", "opencode 配置文件路径(读 embedding 配置用);不设时按 opencode 默认位置找"),
    "GRMP_REGISTRY": (("diag",), "否", "白名单脚本定义目录;不设时为包里的 scripts/registry/"),
    "GRMP_API_HOST": (("diag",), "按连接配置", "中间件地址(连接配置里 host_env 指向的变量)"),
    "GRMP_AUTH_TOKEN": (("diag",), "按连接配置", "中间件令牌(连接配置里 token_env 指向的变量;容器部署由凭据代理注入)"),
    "GRMP_APPKEY": (("diag",), "开签名时必填", "中间件签名的 Appkey"),
    "GRMP_PATH_PREFIX": (("diag",), "必填", "中间件接口路径前缀(中间件团队给出);没有默认值,不设直接报错"),
    "GRMP_PROXY_SOCKET": (("diag",), "否", "凭据代理的套接字(容器部署由平台设置);设了就经代理访问中间件"),
    "GRMP_SM2_PRIVATE_KEY": (("diag",), "全签名档必填", "SM2 私钥(容器部署只在凭据代理里,不进模型所在容器)"),
    "GRMP_SIGN_MODE": (("diag",), "否", "签名档位:full(默认)/ headers-only"),
    "GRMP_SIGN_TIMESTAMP": (("diag",), "否", "时间戳单位:ms(默认)/ s"),
    "GRMP_SIGN_FORMAT": (("diag",), "否", "签名格式:raw(默认)/ der"),
    "GRMP_SIGN_ENCODING": (("diag",), "否", "签名编码:hex(默认)/ base64"),
    "GRMP_SIGN_PAYLOAD": (("diag",), "否", "签名原文的拼法(按中间件约定)"),
    "GRMP_SIGN_USER_ID": (("diag",), "否", "SM2 签名 userId(国标默认值;本行用什么要问清)"),
    "GRMP_USER_ID_HEADER": (("diag",), "否", "调用人工号放进哪个请求头"),
    "GRMP_USER_ID_PARAM": (("diag",), "否", "调用人工号放进哪个报文键"),
    "G_EXPORT_DIR": (("diag",), "否", "慢 SQL 导出文件的目录"),
    "GSDB_PLATFORM_ACCOUNTS": (("diag",), "否", "云平台运维账号(逗号分隔),它们执行的 SQL 不进业务 Top SQL / 慢 SQL;默认已含 rdsAdmin、rdsBackup、rdsMetric、rdsRepl、rdsProxy,这里填的是额外再加的"),
    "GSDB_FANOUT_MAX": (("diag",), "否", "主诊并行子代理分支数上限(默认 3, 0 表示关闭并行退回单支串行)"),
    "GSDB_TRIAGE_CONCURRENCY": (("diag",), "否", "首诊包内部并发采集线程数(默认 3, 范围 1-6;中间件限流时可调低)"),
    "GSDB_WL_MODE": (("diag",), "否", "白名单取数模式(v1.7.1):off / search / run / full,默认 full;off 与 1.7.0 相同,只用诊断技能"),
    "GSDB_WL_BUDGET": (("diag",), "否", "每个问题的白名单「检索,执行,申请」次数上限,默认 3,4,2"),
    "GSDB_WL_MAX_ROWS": (("diag",), "否", "一次白名单取数进入本地再加工的行数上限,默认 2000(超出截断并写明)"),
    "GSDB_WL_PROPOSAL_DISPLAY": (("diag",), "否", "申请的 SQL 写进回答(answer,默认)还是只进申请清单(ledger,回答只写编号与用途)"),
    "GSDB_WL_PROPOSAL_DML": (("diag",), "否", "登记语句写进回答(answer,默认)还是只进申请清单(ledger,由 whitelist.py proposals --export dml 导出)"),
    "GSDB_WL_DOUBTFUL": (("diag",), "否", "只读判定「有疑问」的白名单条目:deny(默认,不执行)/ allow"),
    "GSDB_WL_INSPECT": (("diag",), "否", "巡检独立授权 off 默认关闭、propose 仅申请、run 只读补查、full 补查和申请，均不导出申请"),
    "GSDB_WL_USER_ID": (("diag",), "否", "申请生成的登记语句里填的工号;不设时写占位 <工号>"),
    "GRMP_API_CONCURRENCY": (("diag",), "否", "管控 API 同时在途的调用数(默认 2;中间件转发管控接口限流时可调低)(v1.7.0)"),
    "OPENCODE_PORT": (("inspect",), "否", "归档进程与网关连接本机 OpenCode 的端口，默认 4096，仅内部使用"),
    "OPENCODE_SERVER_PASSWORD_FILE": (("inspect",), "推荐", "归档进程与网关优先从该文件读取认证口令。请挂载同一份服务端密钥，并确保 OpenCode 使用相同口令"),
    "OPENCODE_SERVER_PASSWORD": (("inspect",), "按需", "未指定口令文件时使用。巡检服务必须配置认证，不得将口令写入镜像、前端和日志"),
    "GSDB_INSPECT_RECORD_LEDGER": (("diag",), "运行时注入", "巡检 record 转交子命令时提供本轮台账路径，无须手工设置"),
    "GSDB_RENDER_CALL": (("diag",), "运行时注入", "关联本次主诊工具调用与结论包。运行时为每次调用临时提供，普通命令行可省略"),
    "GSDB_RENDER_UNTIL_MS": (("diag",), "运行时注入", "本轮收尾时刻(毫秒时间戳):离它不够再修正一次时，结论包当场收口、不再退回。运行时为每次调用临时提供，普通命令行可省略"),
    "GSDB_TURN_DEADLINE_MS": (("diag",), "运行时注入", "本轮收尾时刻(毫秒时间戳),交给首诊:首诊内置的只读必查按它给提交和写作留出时间，不够就不跑。运行时为每次首诊临时提供，普通命令行可省略"),
    "GSDB_MUST_CHECK": (("diag",), "否", "设为 0 时首诊不按问题类型当场执行只读必查(排障用);不设为执行"),
    "GSDB_EVIDENCE_TURN": (("diag",), "运行时注入", "本次提问临时标识，仅用于复用相同范围的读数。巡检禁用，命令行缺省时不复用。"),
    "GSDB_ENV_QUESTION": (("diag",), "运行时注入", "变更追溯以本次问题核对可公开的实例名称"),
    "GSDB_ENV_NAMES": (("diag",), "运行时注入", "在当前对话按实例及数据库复用此前已确认公开的名称"),
    "KB_CLIP_ORIGINS": (("kbimport",), "否", "允许剪藏的网站来源(逗号分隔);空 = 网页剪藏关闭"),
    "KB_CLIP_RECEIVER": (("kbimport",), "否", "设为 1 表示本环境有剪藏接收服务(容器部署由平台设置)"),
}

# 只有根规范检索脚本读的变量:巡检包不带检索脚本(根提示词不检索根规范),不给巡检包登记
_ROOTSPEC_ONLY = ("ROOTSPEC_DIR",)
ENV = {k: (pkgs if k in _ROOTSPEC_ONLY else _with_inspect(pkgs), req, desc) for k, (pkgs, req, desc) in ENV.items()}

# 根规范(本行 3 份规范文档)的约定:不在交付包里,随镜像发布
ROOTSPEC = ("根提示词按「本行知识库 → 根规范 → 模型自带知识」的顺序检索。根规范放在 `$GSDB_ROOTSPEC_HOME/docs/`,"
            "用 `$GSDB_ROOTSPEC_HOME/search_docs.py` 检索(md / txt / docx;装了 pdftotext 时也搜 pdf;只读、不联网)。"
            "部署时把本包的 `rootspec/search_docs.py` 放到 `$GSDB_ROOTSPEC_HOME/` 下;行内正式规范由行内放进 `$GSDB_ROOTSPEC_HOME/docs/`,"
            "不进代码仓库。镜像里 `GSDB_ROOTSPEC_HOME=/workspace`,预留了三份模板(第一行带 ROOTSPEC-TEMPLATE 标记,不参与检索)。")

# 交付包里允许出现的顶层条目(自检核对:多一个都不行)
TOP_LEVEL = {
    "diag": ("AGENTS.md", "common", "skills", "plugins", "scripts", "whitelist", "rootspec", "补充说明.md", ".delivery.json"),
    "kbimport": ("AGENTS.md", "common", "skills", "plugins", "rootspec", "补充说明.md", ".delivery.json"),
    "inspect": ("AGENTS.md", "archiver", "common", "skills", "plugins", "scripts", "whitelist", "补充说明.md", ".delivery.json"),
}
