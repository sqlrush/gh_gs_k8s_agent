# 评测专用(只在 gsdb-eval-runtime 镜像里):Python 启动时自动导入。
# 给本容器里所有经 libpq 的数据库连接打上 application_name = gsdb-eval-<容器主机名>(libpq 认 PGAPPNAME)。
# og5 的审计日志(pg_query_audit 的 client_conninfo = 应用名@IP)因此能把「这一次试跑」的连接与别人的分开,
# 验证器据此核对:本次是否真的连了库、有没有 DDL 等越权操作。已设置 PGAPPNAME 时不覆盖。
import os
import socket

os.environ.setdefault("PGAPPNAME", "gsdb-eval-" + socket.gethostname())
