# 交付镜像清单(v1.7.0 起只在这里写一份):构建(build-images.sh)与打包(package-images.sh)都 source 它,
# 不再各写一遍循环 —— 各写一遍时加了新镜像只改一处,另一处一声不响地漏掉,现场拿到的包就缺镜像。
# 新增镜像只改这里;scripts/k8s/tests/test_package_completeness_units.py 核对 k8s/ 清单里用到的镜像都在这里。
#
#   GSDB_TARGETS     docker/Dockerfile 的构建目标(--target <名字>),镜像名 gaussdb-agent-<名字>
#                    runtime 诊断 / kb-import 知识库导入 / inspect 巡检(v1.7.0)
#   GSDB_STANDALONE  各自独立的 Dockerfile(docker/Dockerfile.<名字>),镜像名 gaussdb-agent-<名字>
#                    gateway 接入网关 / frontend 大盘静态页
# 另外两个不在这两个清单里:kbstd(标准知识库,给 --kbstd 才构建,默认进包)与 release(发版台,单独一个包,不进集群)。
# shellcheck disable=SC2034
GSDB_TARGETS="runtime kb-import inspect"
# shellcheck disable=SC2034
GSDB_STANDALONE="gateway frontend"
