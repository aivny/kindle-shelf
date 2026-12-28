#!/usr/bin/env bash
set -euo pipefail

# 用法:
#   ./scripts/build-fpk.sh <你的镜像名> [版本号]
# 示例:
#   ./scripts/build-fpk.sh ghcr.io/yourname/kindle-shelf 1.0.0

IMAGE_REPO="${1:-}"
VERSION="${2:-2.0.2}"
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
FNOS_DIR="${ROOT_DIR}/fnos"

if [[ -z "${IMAGE_REPO}" ]]; then
  echo "用法: $0 <镜像仓库名> [版本号]"
  echo "示例: $0 docker.io/yourname/kindle-shelf 1.0.0"
  exit 1
fi

if ! command -v fnpack >/dev/null 2>&1; then
  echo "未找到 fnpack 命令。请前往 https://developer.fnnas.com/docs/guide/ 下载官方 fnpack 并加入 PATH。"
  exit 1
fi

echo "==> 1. 同步版本号与镜像地址 (${IMAGE_REPO}:${VERSION})"
sed -i.bak -E "s|^version[[:space:]]*=.*|version               = ${VERSION}|" "${FNOS_DIR}/manifest" && rm -f "${FNOS_DIR}/manifest.bak"
sed -i.bak -E "s|image:.*|image: ${IMAGE_REPO}:${VERSION}|" "${FNOS_DIR}/app/docker/docker-compose.yaml" && rm -f "${FNOS_DIR}/app/docker/docker-compose.yaml.bak"

echo "==> 2. 确保脚本为 LF 换行并具有执行权限"
sed -i.bak 's/\r$//' "${FNOS_DIR}/cmd/main" && rm -f "${FNOS_DIR}/cmd/main.bak"
chmod +x "${FNOS_DIR}/cmd/main"

echo "==> 3. 调用官方 fnpack 打包"
cd "${FNOS_DIR}"
fnpack build

echo "==> 完成！请将生成的 .fpk 上传到飞牛「应用中心 -> 设置 -> 手动安装应用」。"
