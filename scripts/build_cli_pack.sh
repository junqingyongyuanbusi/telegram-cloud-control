#!/usr/bin/env bash
# 编译 tgcc-cli 并打出供 /api/cli/package.tgz 自托管分发的 tarball（cli/dist-pack/tgcc-cli.tgz）
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLI_DIR="${ROOT_DIR}/cli"

cd "${CLI_DIR}"
if [ ! -d node_modules ]; then
  npm install
fi
npm run build
rm -rf dist-pack
mkdir -p dist-pack
TARBALL="$(npm pack --pack-destination dist-pack | tail -n 1)"
mv "dist-pack/${TARBALL}" "dist-pack/tgcc-cli.tgz"
echo "已生成自托管 CLI 安装包：${CLI_DIR}/dist-pack/tgcc-cli.tgz"
