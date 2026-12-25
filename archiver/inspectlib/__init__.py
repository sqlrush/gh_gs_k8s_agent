"""巡检 Pod 的守护进程共用件(v1.7.0):过滤层 inspectgw.py 与落盘守护进程 inspect_archiver.py 都用。

ocapi.py     本机 opencode 会话接口的最小客户端(会话、消息、状态、中止、删除、事件流)
assemble.py  一次巡检 → 要落盘的内容(正文、触发输入、证据台账、report.json),含兜底正文
publish.py   整目录原子发布到 NAS(.staging 写好并 fsync 再 rename)、只增不改、本地待补发区

只用标准库;落盘命名与 report.json 的组装校验在 common/inspect/naming.py(巡检编排同一份)。
"""
