#!/usr/bin/env bash
# 构建评测用的全部镜像(在 Mac / OrbStack 上跑):
#   gsdb-eval-runtime:<版本>    被测(诊断环境):产品 runtime 镜像 + 评测外壳(env/Dockerfile),每个被测版本一个
#   gsdb-eval-kbimport:<版本>   被测(知识库导入环境):产品 kb-import 镜像 + 同一套评测外壳
#   gsdb-eval-og:5.0.3 / 7.0.0  一次性 openGauss(env/db/,支持 5.0.3 与 7.0.0 双版本)
#   gsdb-eval-grmp:latest       grmp_mock sidecar + 各版本白名单(env/grmp/,代码取自仓库 agent/)
#
#   env/build.sh                      全部
#   env/build.sh runtime v1.5.6-rc1   只建某个版本的诊断环境被测镜像
#   env/build.sh kbimport v1.5.6-rc1  只建某个版本的导入环境被测镜像
#   env/build.sh og [5.0.3|7.0.0|all] 只建数据库 sidecar(默认同时建本机已有的 5.0.3 / 7.0.0)
#   env/build.sh grmp                 只建 grmp sidecar
#
# 产品镜像名按约定拼:gaussdb-agent-<runtime|kb-import>:agent-<版本>-oc1.18.27(OC_TAG 可改)。
# 新增被测版本:ALL_VERSIONS(诊断,mock 白名单也按它取)/ KB_VERSIONS(导入)加一项,再 env/build.sh grmp 重建白名单。
# EVAL_BUILD_PROXY:构建期下载 get-pip / PyPI 用的代理(容器里看宿主机代理是 host.docker.internal)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../../.." && pwd)
PROXY=${EVAL_BUILD_PROXY-http://host.docker.internal:1082}
OC_TAG=${OC_TAG:-oc1.18.27}
# v1.5.5-rc1 的产品镜像本机已清掉,不再列
ALL_VERSIONS="v1.5.4 v1.5.5-rc3 v1.5.5-rc4 v1.5.5 v1.5.6-rc1 v1.5.7 v1.5.8 v1.5.9 v1.6.0-dev"
KB_VERSIONS="v1.5.5 v1.5.6-rc2 v1.5.6 v1.5.7 v1.5.8 v1.5.9 v1.6.0-dev"

base_of() {  # base_of <runtime|kb-import> <版本>
  case "$2" in
    v[0-9]*.[0-9]*.[0-9]*) echo "gaussdb-agent-$1:agent-$2-$OC_TAG" ;;
    *) echo "版本要写成 vX.Y.Z 或 vX.Y.Z-rcN:$2" >&2; return 1 ;;
  esac
}

need_image() { docker image inspect "$1" >/dev/null 2>&1 || { echo "本机没有镜像 $1" >&2; exit 1; }; }

# 本机已有带 /opt/rk 的评测镜像就直接拷它的验证器 venv(RK_SOURCE),不再经代理现装
rk_source() {
  local img
  for img in $(docker images --format '{{.Repository}}:{{.Tag}}' | grep -E '^gsdb-eval-(runtime|kbimport):'); do
    if docker run --rm --entrypoint test "$img" -x /opt/rk/bin/python 2>/dev/null; then echo "$img"; return 0; fi
  done
}

build_eval() {  # build_eval <runtime|kbimport> <版本>
  local kind=$1 v=$2 product base title rk
  case "$kind" in
    runtime) product=runtime ;;
    kbimport) product=kb-import ;;
    *) echo "不认识的镜像类型 $kind" >&2; exit 2 ;;
  esac
  base=$(base_of "$product" "$v")
  need_image "$base"
  title="gsdb-eval-$kind"
  rk=$(rk_source || true)
  local rk_args=()
  [ -n "$rk" ] && [ "$rk" != "$title:$v" ] && rk_args=(--build-arg RK_SOURCE="$rk")
  docker build --build-arg BASE_IMAGE="$base" --build-arg EVAL_TITLE="$title" ${rk_args[@]+"${rk_args[@]}"} \
    --build-arg HTTPS_PROXY="$PROXY" --build-arg HTTP_PROXY="$PROXY" \
    -t "$title:$v" "$HERE"
  echo "已构建 $title:$v(基于 $base)"
}

build_og_one() {  # build_og_one <5.0.3|7.0.0>
  local tag=$1 base
  case "$tag" in
    5.0.3) base=${OG_503_BASE:-enmotech/opengauss-lite:5.0.3} ;;
    7.0.0) base=${OG_700_BASE:-opengauss/opengauss-server:latest} ;;
    *) echo "不支持的 openGauss 测试库版本 $tag(仅支持 5.0.3 / 7.0.0)" >&2; exit 2 ;;
  esac
  need_image "$base"
  docker build --build-arg OG_IMAGE="$base" -t "gsdb-eval-og:$tag" "$HERE/db"
  echo "已构建 gsdb-eval-og:$tag(基于 $base)"
}

build_og() {
  local want=${1:-all}
  case "$want" in
    5.0.3|7.0.0) build_og_one "$want" ;;
    all)
      build_og_one 5.0.3
      if docker image inspect "${OG_700_BASE:-opengauss/opengauss-server:latest}" >/dev/null 2>&1; then
        build_og_one 7.0.0
      else
        echo "跳过 gsdb-eval-og:7.0.0:本机没有 ${OG_700_BASE:-opengauss/opengauss-server:latest}" >&2
      fi ;;
    *) echo "用法:env/build.sh og [5.0.3 | 7.0.0 | all]" >&2; exit 2 ;;
  esac
}

# 白名单:从每个版本的产品 runtime 镜像里取 registry(对应「现场按该版本导入了白名单」),作为构建上下文 wlsrc 传进去
build_grmp() {
  local tmp v img cid
  local have=""
  tmp=$(mktemp -d)
  for v in $ALL_VERSIONS; do
    img=$(base_of runtime "$v")
    # 本机已清掉的老版本跳过(白名单里就没有它);最后一个版本必须在
    if ! docker image inspect "$img" >/dev/null 2>&1; then echo "跳过 $v:本机没有 $img" >&2; continue; fi
    cid=$(docker create "$img")
    docker cp "$cid:/opt/agent/config/opencode/skills/scripts/registry" "$tmp/$v" >/dev/null
    docker rm "$cid" >/dev/null
    have="$have $v"
  done
  local current=${ALL_VERSIONS##* }
  img=$(base_of runtime "$current"); need_image "$img"
  # mock 自己跑在最后一个版本的产品镜像的 Python 上(psycopg2 / PyYAML / cryptography 都在)
  docker build --build-context agent="$REPO/agent" --build-context wlsrc="$tmp" \
    --build-arg MOCK_BASE="$img" --build-arg WL_VERSIONS="${have# }" -t gsdb-eval-grmp:latest -t "gsdb-eval-grmp:$current" "$HERE/grmp"
  rm -rf "$tmp"
  echo "已构建 gsdb-eval-grmp:latest(mock 代码取自 $REPO/agent;白名单${have})"
}

case "${1:-all}" in
  runtime) if [ -n "${2:-}" ]; then build_eval runtime "$2"; else for v in $ALL_VERSIONS; do build_eval runtime "$v"; done; fi ;;
  kbimport) if [ -n "${2:-}" ]; then build_eval kbimport "$2"; else for v in $KB_VERSIONS; do build_eval kbimport "$v"; done; fi ;;
  og) build_og "${2:-all}" ;;
  grmp) build_grmp ;;
  all) for v in $ALL_VERSIONS; do build_eval runtime "$v"; done
       for v in $KB_VERSIONS; do build_eval kbimport "$v"; done
       build_og all; build_grmp ;;
  *) echo "用法:env/build.sh [all | runtime [版本] | kbimport [版本] | og [5.0.3|7.0.0|all] | grmp]" >&2; exit 2 ;;
esac
