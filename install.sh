#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

MODE="${1:-auto}"
PORT="${KUAIYING_PORT:-8765}"

say() { printf '\n\033[1;36m%s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*"; }
die() { printf '\033[1;31m%s\033[0m\n' "$*" >&2; exit 1; }

if [[ ! -f "$ROOT/compose.yaml" ]]; then
  TARGET="${KUAIYING_DIR:-$HOME/kuaiying}"
  command -v git >/dev/null 2>&1 || die "当前目录没有项目文件，请先安装 git，或手动下载仓库。"
  if [[ -d "$TARGET/.git" ]]; then
    say "更新已有项目：$TARGET"
    git -C "$TARGET" pull --ff-only
  else
    say "下载快影到 $TARGET"
    git clone --depth 1 https://github.com/kaixin88/kuaiying.git "$TARGET"
  fi
  exec bash "$TARGET/install.sh" "$@"
elif [[ -d "$ROOT/.git" ]] && command -v git >/dev/null 2>&1 && [[ "${KUAIYING_SKIP_GIT_PULL:-0}" != "1" ]]; then
  if git -C "$ROOT" diff --quiet --ignore-submodules HEAD -- 2>/dev/null; then
    say "正在拉取最新每日更新代码..."
    git -C "$ROOT" pull --ff-only || warn "拉取远端更新未成功，继续使用当前本地版本部署。"
  fi
fi

case "$MODE" in
  auto|docker|native) ;;
  -h|--help|help)
    cat <<'EOF'
用法：./install.sh [auto|docker|native]

auto   有 Docker Compose 就用 Docker，否则用本机 Python + systemd
docker 用 Docker Compose 启动网页、自动追剧和内置 Pansou
native 用本机 Python 虚拟环境，并安装 systemd 用户服务（Linux）
EOF
    exit 0
    ;;
  *) die "未知安装方式：$MODE" ;;
esac

set_env() {
  local key="$1" value="$2"
  if grep -q "^${key}=" .env; then
    sed -i "s|^${key}=.*|${key}=${value}|" .env
  else
    printf '%s=%s\n' "$key" "$value" >> .env
  fi
}

prepare_env() {
  [[ -f .env ]] || cp .env.example .env
  set_env TZ "${TZ:-Asia/Shanghai}"
  set_env KUAIYING_PORT "$PORT"
  set_env PUID "$(id -u)"
  set_env PGID "$(id -g)"
}

local_ip() {
  local ip=""
  if command -v hostname >/dev/null 2>&1; then
    ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  fi
  printf '%s' "${ip:-NAS的局域网地址}"
}

print_url() {
  local token_file="$1"
  local token
  token="$(cat "$token_file")"
  say "安装完成"
  printf '打开：http://%s:%s/?key=%s\n' "$(local_ip)" "$PORT" "$token"
  printf '密钥文件：%s\n' "$token_file"
  printf '这个链接等同于账号密码，不要发到公开群里。\n'
}

wait_token() {
  local token_file="$1" i
  for i in $(seq 1 60); do
    if [[ -s "$token_file" ]]; then
      return 0
    fi
    sleep 2
  done
  return 1
}

install_docker() {
  command -v docker >/dev/null 2>&1 || die "没有找到 docker。请先安装 Docker，或改用 ./install.sh native"
  docker compose version >/dev/null 2>&1 || die "Docker 已安装，但没有 docker compose 插件。请升级 Docker，或改用 native。"
  prepare_env
  mkdir -p data downloads
  say "构建并启动 Docker 服务（首次会下载镜像，可能需要几分钟）"
  docker compose pull pansou 2>/dev/null || true
  docker compose up -d --build
  if wait_token "$ROOT/data/ui-token.txt"; then
    print_url "$ROOT/data/ui-token.txt"
    docker compose ps
  else
    warn "服务已启动，但还没有生成访问密钥。请查看日志：docker compose logs -f kuaiying"
    exit 1
  fi
}

choose_search_service() {
  if [[ -n "${PANSOU_URL:-}" ]]; then
    printf '%s' "$PANSOU_URL"
    return
  fi
  if command -v curl >/dev/null 2>&1; then
    if curl -fsS --max-time 3 "http://127.0.0.1:8898/api/health" >/dev/null 2>&1; then
      printf '%s' "http://127.0.0.1:8898"
      return
    fi
    if curl -fsS --max-time 3 "http://127.0.0.1:8888/api/health" >/dev/null 2>&1; then
      printf '%s' "http://127.0.0.1:8888"
      return
    fi
  fi
  printf ''
}

set_native_search_service() {
  local url="$1"
  [[ -n "$url" ]] || return 0
  # 本机回环 Pansou 通过 systemd 环境变量注入；仅外部自定义地址才合并进 config.json，绝不清空用户已有配置。
  if [[ "$url" == http://127.0.0.1* || "$url" == http://localhost* || "$url" == http://\[::1\]* ]]; then
    return 0
  fi
  (cd "$ROOT/nas" && PANSOU_URL_VALUE="$url" .venv/bin/python - <<'PY'
import json, os
from pathlib import Path
path = Path("config.json")
cfg = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
url = os.environ.get("PANSOU_URL_VALUE", "").strip()
existing = [x for x in (cfg.get("search_services") or []) if x]
if url and url not in existing:
    existing.append(url)
cfg["search_services"] = existing
path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  )
}

install_native_services() {
  local internal_url="${1:-}"
  command -v systemctl >/dev/null 2>&1 || return 1
  systemctl --user show-environment >/dev/null 2>&1 || return 1
  local unit_dir="$HOME/.config/systemd/user"
  mkdir -p "$unit_dir"
  local env_line=""
  if [[ -n "$internal_url" ]]; then
    env_line="Environment=KUAIYING_INTERNAL_SEARCH_SERVICES=$internal_url"
  fi
  for svc in kuaiying-ui.service kuaiying-agent.service; do
    sed -e "s|/opt/kuaiying/nas|$ROOT/nas|g" -e "s|--port 8765|--port $PORT|g" \
      "$ROOT/nas/systemd/$svc" > "$unit_dir/$svc"
    if [[ -n "$env_line" ]] && ! grep -q "KUAIYING_INTERNAL_SEARCH_SERVICES" "$unit_dir/$svc"; then
      sed -i "/^\[Service\]/a $env_line" "$unit_dir/$svc"
    fi
  done
  systemctl --user daemon-reload
  systemctl --user enable kuaiying-ui.service kuaiying-agent.service
  systemctl --user restart kuaiying-ui.service kuaiying-agent.service
  loginctl enable-linger "$USER" 2>/dev/null || true
  return 0
}

install_native() {
  command -v python3 >/dev/null 2>&1 || die "需要 Python 3.10+（命令 python3 不可用）"
  say "安装 Python 依赖（光鸭 Node 运行环境按需安装）"
  bash "$ROOT/nas/install.sh"

  local service
  service="$(choose_search_service)"
  set_native_search_service "$service"
  if [[ -z "$service" ]]; then
    warn "没有检测到本机 Pansou；内置快搜仍可用，如需更多结果可在设置页或 config.json 里补 search_services。"
  else
    printf '聚合搜索服务：%s\n' "$service"
  fi

  if install_native_services "$service"; then
    wait_token "$ROOT/nas/data/ui-token.txt" || true
    print_url "$ROOT/nas/data/ui-token.txt"
    printf '\n服务状态：systemctl --user status kuaiying-ui kuaiying-agent\n'
    printf '查看日志：journalctl --user -u kuaiying-ui -f\n'
  else
    warn "当前环境没有可用的 systemd 用户服务，已安装依赖和配置，但未设置开机自启。"
    printf '手动启动网页：cd %s/nas && .venv/bin/python kuaiying.py ui --host 0.0.0.0 --port %s\n' "$ROOT" "$PORT"
    printf '手动启动自动追剧：cd %s/nas && .venv/bin/python kuaiying.py run --daemon\n' "$ROOT"
  fi
}

if [[ "$MODE" == "native" ]]; then
  install_native
elif [[ "$MODE" == "docker" ]]; then
  install_docker
elif command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  install_docker
else
  install_native
fi
