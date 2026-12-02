"""把数据库 / 中间件的原始报错翻成一句现场 DBA 看得懂的话。

只做「已知模式 → 提示」的**追加**:原文一字不动、不吞,提示跟在后面。
原因:现场把「HTTP Error 400:」后面一片空白追成了参数名问题,两天没碰到真因
(备机读不了 unlogged 表)。原文是证据,提示是方向,两样都要在。

两条访问路径共用:中间件路径(client.py)与直连路径(runner.py)。
"""
from __future__ import annotations

import re
from typing import Sequence, Tuple

# 单项报错的兜底说法(2026-11-12 现场要求:每一项都要说「这一项查不了、不影响其余部分」)。
# 2026-12-01 v1.5.5:单独成常量 —— 健康检查把同一原因的多项合并成一句时(「无法查询的部分」)要去掉它:
# 合并后说「这一项」不通,全部查不了时说「不影响其余部分」更是自相矛盾。
ITEM_SCOPE = "这一项无法查询,不影响其余部分。"

# 中间件执行失败只回这一句、不带数据库原始报错时的特征串(现场 GRMP 的原样,2026-11-12 回归)
MIDDLEWARE_ONLY = "agent诊断脚本执行失败"
# 同一原因合并成一句(limits.unavailable_section)、或说实例级结论时,用这句人话代替原文(2026-12-01 v1.5.5)。
# Harbor 试跑:WDR / 健康检查全部查不了时原样转出「HTTP 400 Bad Request;中间件返回:agent诊断脚本执行失败」,
# 模型三次里三次复述「执行失败」。原文对用户没有信息量(数据库的原始报错只在中间件日志里),人话里说清原因与找谁;
# 详情编号照带,原文在本机诊断日志。单项的提示(with_hint 追加在原文后面的那段)不变。
MIDDLEWARE_REASON = ("中间件对诊断脚本的调用没有成功,数据库的原始报错只记在中间件日志里;"
                     "请把出错时间交给中间件团队查原因(常见原因:执行账号无权限、白名单未导入、"
                     "登录「未直连」而表在业务库、本实例没有该视图或列)")
_DETAIL_GROUP = re.compile(r"[(（]\s*详情编号[^)）]*[)）]")

# (任一子串命中(不分大小写) → 提示)。顺序即优先级,只取第一条命中的。
_HINTS: Sequence[Tuple[Tuple[str, ...], str]] = (
    (("cannot be accessed on the standby",),
     "当前连接的是备机:dbe_perf.statement_history 这类 unlogged 表在备机上读不到。"
     "用主库 IP 重新 gaussdb-login;或接受降级——取 SQL 文本时会退到 dbe_perf.statement"
     "(归一化文本,参数值是占位符,可用 --bind 补)"),
    # 备机的第二种形态(2026-09-06 现场):恢复期禁用 WAL 控制函数,如 pg_current_xlog_location()
    (("recovery is in progress", "cannot be executed during recovery"),
     "当前连接的是备机(实例处于恢复态):WAL 控制函数(如 pg_current_xlog_location)在备机上被禁止执行。"
     "用主库 IP 重新 gaussdb-login;若是调度侧把诊断任务派到了备机,请在调度侧核对 dataIp 的主备属性"),
    (("enable_stmt_track", "track_stmt_stat_level", "track_stmt_parameter"),
     "实例未开启语句跟踪(enable_stmt_track / track_stmt_stat_level),statement 类视图没有数据;请 DBA 开启后再查"),
    (("permission denied",), ""),                     # 占位:文案由 _permission_hint 按对象名生成
    (("canceling statement due to statement timeout", "statement timeout", "query timeout"),
     "语句超时被取消:缩小时间窗或提高阈值让结果变少;中间件侧的超时由 GRMP 配置决定"),
    # 行方中间件的切库(dbName)报错(2026-11-11 现场):库名为空 = 白名单把这条登记成要带库名、本次没带
    (("在目标高斯实例中不存在",), ""),                 # 占位:文案由 _db_missing_hint 按库名空 / 非空生成
    # 中间件认不出调用方(2026-11-26 现场:新部署的容器版登录失败,模型把它猜成「库名不被受理」)。现场 09-18 加固后
    # 中间件按三道门验请求:调用方范围(Appkey 已登记)→ 重放(Timestamp)→ 签名;第一道不过就回这一句。
    # 客户端在 GRMP_APPKEY 为空时根本不带 Appkey / Timestamp / Signature 三个头,新部署漏填它是最常见的成因
    (("调用方不存在",),
     "中间件认不出调用方:请求里没带 Appkey,或带的 Appkey 没在中间件登记。这与库名、实例、SQL 都无关,不要让 DBA 改库。"
     "请部署人员核对智能体配置(K8s 部署是 agent-config)里的 GRMP_APPKEY:整个智能体共用一个,由中间件团队分配,"
     "照原来能用的那套配置填,不能留空;同时确认本人的中间件令牌(grmp-token-<工号>)已配置。改完重新打开对话再登录"),
    (("查询不到对应高斯实例", "instance not found"),
     "中间件按 dataIp 找不到实例:登录用的 IP 必须是 GRMP 里登记的实例 IP,不是主机管理 IP"),
    # 行方中间件执行失败只回这一句,数据库的原始报错只记在它自己的日志里(2026-11-12 回归:原先认不出、不加提示,
    # 界面上只剩一句 HTTP 400,也没有「这一项无法查询」的兜底说法)。原因猜不准,只列常见的几种,动作不指向改库 / 授权。
    # 2026-12-01 v1.5.5 压到 150 字以内(原约 190 字;一个全挂的库每维一遍,健康检查输出 17KB):
    # 保留「中间件只回了这一句」「原文在中间件日志」「找中间件团队」,常见原因并成一句。
    # 不再写「执行失败」四个字 —— 原文里已经有了,合并成一句时同一个词不出现两遍
    ((MIDDLEWARE_ONLY,),
     ITEM_SCOPE + "中间件只回了这一句,数据库的原始报错只记在中间件日志里,要查原因请把出错时间交给中间件团队。"
     "常见原因:登录「未直连」而表在业务库、执行账号无权限、本实例没有该视图或列"),
    # 函数级 does not exist 必须排在通用 does not exist 之前:三种原因不同,给的动作也不同
    (("function ", " does not exist"), ""),             # 占位:文案由 _function_hint 生成(需两个子串同时命中)
    (("relation ", " does not exist"), ""),             # 占位:文案由 _relation_hint 生成(不带 schema 的表先怀疑 search_path)
    (("schema ", " does not exist"),
     "schema 不存在:先确认这个 schema 在登录时给的那个库里 —— 已切到业务库(登录写「已直连」)时,表、索引、执行计划都在那个业务库上取,"
     "别的库里的 schema 看不到,换库请用那个库名重新登录;没切库时取数在 postgres 上,业务库里的 schema 同样看不到"),
    (("does not exist",),
     "这一项无法按此方式查询:本实例没有这个视图 / 列 / 对象(内核版本或兼容模式不同),不影响其余部分的结论与报告"),
)

_RELATION_RE = re.compile(r"permission denied for (relation|table|view|function|schema|sequence)\s+([\w.\"]+)", re.I)
_FUNCTION_RE = re.compile(r"function\s+([\w.\"]+)\s*\(([^)]*)\)\s+does not exist", re.I)


def _permission_hint(text: str) -> str:
    """按报错点名的对象种类给动作:schema 要 USAGE(监控 schema 实为 MONADMIN),函数要 EXECUTE,表/视图要 SELECT。
    一律说「授 SELECT」会让 DBA 对 dbe_perf 白授一次——现场实测 kf_lowpriv 读 dbe_perf 报的正是 schema 级。"""
    m = _RELATION_RE.search(text or "")
    if not m:
        return ("这一项无法查询:执行账号没有报错点名对象的访问权限(生产环境权限固定),不影响其余部分的结论与报告"
                "(要启用这一项需给执行账号该对象的权限;系统表如 pg_user_status 默认只对高权限角色开放)")
    kind, obj = m.group(1).lower(), m.group(2).strip('"')
    if kind == "schema":
        return (f"这一项无法查询:执行账号没有 schema {obj} 的访问权限(生产环境权限固定),不影响其余部分的结论与报告"
                f"(要启用这一项需该 schema 的 USAGE 权限;dbe_perf / snapshot 这类监控 schema 实际要 MONADMIN 角色)")
    if kind == "function":
        return (f"这一项无法查询:执行账号没有函数 {obj} 的执行权限(生产环境权限固定),不影响其余部分的结论与报告"
                f"(要启用这一项需 EXECUTE 权限;内核私有函数通常只对 sysadmin / monadmin 开放)")
    return (f"这一项无法查询:执行账号没有对象 {obj} 的访问权限(生产环境权限固定),不影响其余部分的结论与报告"
            f"(要启用这一项需 {obj} 的 SELECT 权限;系统表如 pg_user_status 默认只对高权限角色开放)")


def _function_hint(text: str) -> str:
    m = _FUNCTION_RE.search(text or "")
    if not m:
        return ""
    name, args = m.group(1).strip('"'), (m.group(2) or "").strip()
    return (
        f"函数 {name} 按「名字 + 实参类型({args or '无参'})」在当前 database 里找不到匹配的函数定义。"
        f"报错里的实参类型是**调用时传的**,不代表已存在的重载。三种原因分开查:"
        f"① 函数存在但实参类型不符(int8→int4 无隐式转换;注意 505.2.1.SPC0600 实测签名是 gs_get_explain(bigint),"
        f"文档写的 (integer) 已过时,pid 是 64 位线程号应按 bigint 传)——按库里的真实签名显式转型;"
        f"② 函数定义逐 database 独立——请 DBA 在脚本连接的同一个 database 里核对 {name} 是否存在、参数签名是什么,"
        f"并与 postgres 库比对;"
        f"③ 集群升级后 catalog 升级未提交,新函数尚未写入。openGauss 本身没有 gs_get_explain / gs_get_kernel_info,"
        f"对 openGauss 这不算异常"
    )


_RELATION_MISSING_RE = re.compile(r'relation\s+"?([\w.]+)"?\s+does not exist', re.I)


def _relation_hint(text: str) -> str:
    """表 / 视图不存在。不带 schema 的名字先怀疑 search_path(sqltune 现场 400 的成因):业务 SQL 的表名
    靠应用账号的 search_path 解析,中间件执行账号的 search_path 是 "$user", public,解析不到。
    带 schema 的多半是系统视图,那才是版本差异 / 注册错库。"""
    m = _RELATION_MISSING_RE.search(text or "")
    if not m:
        return ""
    name = m.group(1)
    if "." in name:
        return (f"这一项无法按此方式查询:本实例没有对象 {name}(内核版本或兼容模式不同),不影响其余部分的结论与报告")
    return (f"表 / 视图 {name} 找不到,而它没带 schema:多半不是不存在,是执行账号的 search_path 里没有它所在的 schema。"
            f"业务 SQL 的表名靠应用账号的 search_path 解析,中间件执行账号的 search_path 默认是 \"$user\", public。"
            f"解决:在 SQL 里把表名写全为 schema.表 后重跑(取执行计划时智能体会先自动补全);"
            f"仍取不到时这一项无法查询,不影响其余部分的结论与报告")


_DB_MISSING_RE = re.compile(r"数据库\[([^\]]*)\]在目标高斯实例中不存在")


def _db_missing_hint(text: str) -> str:
    """行方中间件按 dbName 切库时库不存在。库名为空:这条脚本在行方白名单里声明了 dbName(登记成业务库类)而本次没带——
    中间件不会退回 postgres,直接报这一句(11-11 现场实测)。库名非空:登录给的业务库名在实例上找不到。"""
    m = _DB_MISSING_RE.search(text or "")
    if not m:
        return ""
    name = m.group(1).strip()
    if not name:
        return ("中间件要求这条脚本带库名(dbName)而这次没带:行方白名单里这条脚本的执行库标注与本版不一致(被登记成了业务库类)。"
                "智能体会自动按 postgres 库重试一次;要根治,请白名单团队导入 scripts-delta-20261111.sql,"
                "以它为准覆盖手工改过的记录。这不是数据库或参数的问题,不要让 DBA 改库")
    return (f"实例上没有库「{name}」:核对登录时 --database 给的业务库名(拼写、大小写),"
            f"或换一个确实存在的业务库重新 gaussdb-login;它会作为 dbName 传给中间件去切库")


def explain(text: str) -> str:
    """已知报错模式对应的中文提示;认不出来返回空串,由调用方决定要不要追加。"""
    low = (text or "").lower()
    for needles, hint in _HINTS:
        if needles == ("在目标高斯实例中不存在",):
            if needles[0] in (text or ""):
                made = _db_missing_hint(text)
                if made:
                    return made
            continue
        if needles == ("schema ", " does not exist"):
            # 两个子串都要命中:只看「任一」会把 column / type … does not exist 都说成 schema 不存在(1.4.11 的缺陷)
            if all(n in low for n in needles):
                return hint
            continue
        if needles == ("function ", " does not exist"):
            if all(n in low for n in needles):
                made = _function_hint(text)
                if made:
                    return made
            continue
        if needles == ("relation ", " does not exist"):
            if all(n in low for n in needles):
                made = _relation_hint(text)
                if made:
                    return made
            continue
        if any(n.lower() in low for n in needles):
            if needles == ("permission denied",):
                return _permission_hint(text)
            return hint
    return ""


def with_hint(message: str) -> str:
    """原文 + 换行 + 「提示:…」;认不出来就原样返回。"""
    hint = explain(message)
    return f"{message}\n提示:{hint}" if hint else message


def plain_reason(text: str) -> str:
    """合并说明 / 实例级一句话里用的原因(2026-12-01 v1.5.5)。

    原因里只有中间件「agent诊断脚本执行失败」那一句时,换成 MIDDLEWARE_REASON,原文里的「(详情编号 …)」原样接在后面
    (limits 按编号汇总);其余原因原样返回 —— 原文是证据,只有这一种原文对用户没有信息量。
    """
    raw = text or ""
    if MIDDLEWARE_ONLY not in raw:
        return raw
    return MIDDLEWARE_REASON + "".join(_DETAIL_GROUP.findall(raw))


def ensure_hint(message: str) -> str:
    """已经带过「提示:」的原样返回,否则追加——直连原始会话那条路的 DBError 没经过 runner,
    skill 的收尾处用它补一次提示,而中间件路径的 QueryError 早就带了,不会叠两次。"""
    return message if "\n提示:" in (message or "") else with_hint(message)
