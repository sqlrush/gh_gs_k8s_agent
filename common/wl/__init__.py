"""白名单取数与 SQL 申请(v1.7.1)的共用部分。

取数三级:一级技能;二级在 GRMP 白名单里找能覆盖需求的条目、按编号加参数执行、必要时在本机内存里再加工;
三级白名单里没有时提交申请(只读检查、预检、登记语句、申请台账)。入口是技能 gaussdb-whitelist 的 whitelist.py。

模块:
  settings                开关与限额(环境变量;别的线只读本模块,不重复解析)
  sqltoken / sqlwords     切词与词表
  sqlparse / sqlparts     轻量 SQL 解析:归一化、指纹、数据来源 / 输出列 / 过滤列 / 占位符
  readonly + forbidden.yaml  只读判定(去注释与字符串后判定,三级结论)
  localdefs               本机登记目录(我方 / 宽口径条目的正文)与技能归属
  catalog                 白名单索引:条目来源、所属技能、执行库、可执行判定与原因
  match / localsql_hint   候选匹配与结论、建议的本地 SQL
  params                  参数按登记类型严格校验
  localsql / runflow      本机内存 SQLite 再加工、按编号执行与结果整理
  propose / propose_check / regdml / proposals / answer   三级申请:检查、登记语句、申请台账、回答区块
  budget                  每个问题的次数上限
  render / cmds           给模型看的 Markdown、各子命令的处理
  doctor                  部署自检汇总(summarize(runner) -> dict,gaussdb-login 自检也用)
  echo                    回答出口检查:是否复述了白名单条目正文
"""
