#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PYTHON=${PYTHON:-python3}
"$PYTHON" -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt

if [ "${INSTALL_GUANGYA:-0}" = "1" ]; then
  NODE_VERSION=v20.18.3
  SYSTEM_NODE=$(command -v node || true)
  NODE_OK=0
  if [ -n "$SYSTEM_NODE" ]; then
    NODE_MAJOR=$($SYSTEM_NODE -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)
    [ "$NODE_MAJOR" -ge 20 ] && NODE_OK=1
  fi
  if [ "$NODE_OK" -eq 0 ] && [ ! -x .runtime/node/bin/node ]; then
    case "$(uname -m)" in
      x86_64|amd64) NODE_ARCH=x64 ;;
      aarch64|arm64) NODE_ARCH=arm64 ;;
      *) echo "当前 CPU 架构需要自行安装 Node.js 20+" >&2; exit 1 ;;
    esac
    mkdir -p .runtime/node .runtime/downloads
    ARCHIVE=".runtime/downloads/node.tar.xz"
    PACKAGE="node-${NODE_VERSION}-linux-${NODE_ARCH}"
    URL="https://nodejs.org/dist/${NODE_VERSION}/${PACKAGE}.tar.xz"
    echo "下载项目私有 Node.js ${NODE_VERSION}（不修改系统）..."
    if command -v curl >/dev/null 2>&1; then
      curl -fL --retry 2 --connect-timeout 20 "$URL" -o "$ARCHIVE" || \
        curl -fL --retry 2 "https://npmmirror.com/mirrors/node/${NODE_VERSION}/${PACKAGE}.tar.xz" -o "$ARCHIVE"
    elif command -v wget >/dev/null 2>&1; then
      wget -O "$ARCHIVE" "$URL" || wget -O "$ARCHIVE" "https://npmmirror.com/mirrors/node/${NODE_VERSION}/${PACKAGE}.tar.xz"
    else
      echo "需要 curl 或 wget 下载光鸭运行环境" >&2; exit 1
    fi
    tar -xJf "$ARCHIVE" -C .runtime/node --strip-components=1
    rm -f "$ARCHIVE"
  fi
else
  echo "跳过光鸭 Node 运行环境：只有使用光鸭授权/转存时才需要 Node.js 20+。"
  echo "以后需要光鸭时运行：INSTALL_GUANGYA=1 ./install.sh"
fi

python kuaiying.py init
printf '\n安装完成。启动网页：\n  .venv/bin/python kuaiying.py ui --host 0.0.0.0 --port 8765\n启动后，搜索、转存、下载、授权和追剧都可在网页完成。\n'
