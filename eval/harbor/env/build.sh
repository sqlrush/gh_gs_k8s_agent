#!/usr/bin/env bash
# 构建评测用的全部镜像(在 Mac / OrbStack 上跑):
#   gsdb-eval-runtime:<版本>   被测:产品 runtime 镜像 + 评测外壳(env/Dockerfile),每个被测版本一个
#   gsdb-eval-og:5.0.3         一次性 openGauss(env/db/)
#   gsdb-eval-grmp:latest      grmp_mock sidecar + 各版本白名单(env/grmp/,代码取自仓库 agent/)
#
#   env/build.sh                     全部
#   env/build.sh runtime v1.5.5-rc1  只建某个版本的被测镜像
#   env/build.sh og | grmp           只建 sidecar
#
# 版本与产品镜像的对应在 base_of() 里(macOS 自带 bash 3.2,没有关联数组);
# 新增被测版本:base_of 加一行、ALL_VERSIONS 加一项,再在 env/grmp/Dockerfile 加一份 registry 来源。
# EVAL_BUILD_PROXY:构建期下载 get-pip / PyPI 用的代理(容器里看宿主机代理是 host.docker.internal)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../../.." && pwd)
PROXY=${EVAL_BUILD_PROXY-http://host.docker.internal:1082}
ALL_VERSIONS="v1.5.4 v1.5.5-rc1 v1.5.5-rc3 v1.5.5-rc4"
base_of() {
  case "$1" in
    v1.5.4) echo gaussdb-agent-runtime:agent-v1.5.4-oc1.18.27 ;;
    v1.5.5-rc1) echo gaussdb-agent-runtime:agent-v1.5.5-rc1-oc1.18.27 ;;
    v1.5.5-rc3) echo gaussdb-agent-runtime:agent-v1.5.5-rc3-oc1.18.27 ;;
    v1.5.5-rc4) echo gaussdb-agent-runtime:agent-v1.5.5-rc4-oc1.18.27 ;;
    *) echo "不认识的版本 $1(可选:$ALL_VERSIONS)" >&2; return 1 ;;
  esac
}

need_image() { docker image inspect "$1" >/dev/null 2>&1 || { echo "本机没有镜像 $1" >&2; exit 1; }; }

build_runtime() {
  local v=$1 base
  base=$(base_of "$v")
  need_image "$base"
  # 本机已有带 /opt/rk 的评测镜像就直接拷它的验证器 venv(RK_SOURCE),不再经代理现装
  local rk_args=() img
  for img in $(docker images --format '{{.Repository}}:{{.Tag}}' | grep '^gsdb-eval-runtime:' | grep -v ":$v\$"); do
    if docker run --rm --entrypoint test "$img" -x /opt/rk/bin/python 2>/dev/null; then rk_args=(--build-arg RK_SOURCE="$img"); break; fi
  done
  docker build --build-arg BASE_IMAGE="$base" ${rk_args[@]+"${rk_args[@]}"} \
    --build-arg HTTPS_PROXY="$PROXY" --build-arg HTTP_PROXY="$PROXY" \
    -t "gsdb-eval-runtime:$v" "$HERE"
  echo "已构建 gsdb-eval-runtime:$v(基于 $base)"
}

build_og() {
  need_image enmotech/opengauss-lite:5.0.3
  docker build -t gsdb-eval-og:5.0.3 "$HERE/db"
  echo "已构建 gsdb-eval-og:5.0.3"
}

build_grmp() {
  for v in $ALL_VERSIONS; do need_image "$(base_of "$v")"; done
  docker build --build-context agent="$REPO/agent" -t gsdb-eval-grmp:latest "$HERE/grmp"
  echo "已构建 gsdb-eval-grmp:latest(mock 代码取自 $REPO/agent)"
}

case "${1:-all}" in
  runtime) if [ -n "${2:-}" ]; then build_runtime "$2"; else for v in $ALL_VERSIONS; do build_runtime "$v"; done; fi ;;
  og) build_og ;;
  grmp) build_grmp ;;
  all) for v in $ALL_VERSIONS; do build_runtime "$v"; done; build_og; build_grmp ;;
  *) echo "用法:env/build.sh [all | runtime [版本] | og | grmp]" >&2; exit 2 ;;
esac
