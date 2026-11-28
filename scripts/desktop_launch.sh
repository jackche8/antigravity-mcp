#!/usr/bin/env bash
# Desktop double-click launcher for Antigravity Agent Hub.
# - If the local daemon (127.0.0.1:4319) is not running, starts it detached in the background
#   and waits for /api/health readiness.
# - Then opens http://127.0.0.1:4319/ in the default browser (pass --no-open to skip browser).
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${AGY_HUB_HOST:-127.0.0.1}"
PORT="${AGY_HUB_PORT:-4319}"
HUB_URL="http://${HOST}:${PORT}"
DATA_DIR="${AGY_HUB_DATA_DIR:-$HOME/.local/share/agy-hub}"
DAEMON_LOG="$DATA_DIR/daemon.log"
LAUNCH_LOG="$DATA_DIR/desktop_launch.log"
AGY_AGENT_BIN="$ROOT/.venv/bin/agy-agent"

OPEN_BROWSER=1
for arg in "$@"; do
  if [ "$arg" = "--no-open" ]; then
    OPEN_BROWSER=0
  fi
done

mkdir -p "$DATA_DIR"
exec >>"$LAUNCH_LOG" 2>&1
echo "==== $(date '+%F %T') desktop launch (hub=$HUB_URL open=$OPEN_BROWSER)"

notify() {
  echo "$1"
  if command -v notify-send >/dev/null 2>&1 && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}${DBUS_SESSION_BUS_ADDRESS:-}" ]; then
    timeout 2 notify-send -a "Antigravity 控制台" "Antigravity 控制台" "$1" >/dev/null 2>&1 </dev/null &
  fi
}

fail_dialog() {
  notify "$1"
  if [ "$OPEN_BROWSER" -eq 1 ] && command -v zenity >/dev/null 2>&1 && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    zenity --error --title="Antigravity 控制台启动失败" --text="$1" 2>/dev/null || true
  fi
  exit 1
}

is_healthy() {
  curl --noproxy '*' -fsS --max-time 2 "${HUB_URL}/api/health" >/dev/null 2>&1
}

STARTED_NOW=0
if is_healthy; then
  echo "Daemon already running at $HUB_URL"
else
  if [ ! -x "$AGY_AGENT_BIN" ]; then
    fail_dialog "未找到可执行文件：${AGY_AGENT_BIN}，请先在项目根目录运行 uv sync。"
  fi

  cd "$ROOT" || fail_dialog "无法进入项目目录：${ROOT}"
  setsid nohup "$AGY_AGENT_BIN" daemon --host "$HOST" --port "$PORT" </dev/null >>"$DAEMON_LOG" 2>&1 &
  NEW_PID=$!
  echo "Spawned agy-agent daemon PID=$NEW_PID"

  READY=0
  for _ in $(seq 1 50); do
    if is_healthy; then
      READY=1
      break
    fi
    if ! kill -0 "$NEW_PID" 2>/dev/null; then
      break
    fi
    sleep 0.2
  done

  if [ "$READY" -ne 1 ]; then
    fail_dialog "守护进程启动失败或超时，请查看日志：${DAEMON_LOG}"
  fi
  STARTED_NOW=1
  notify "守护进程已启动，正在打开控制台：${HUB_URL}/"
fi

if [ "$OPEN_BROWSER" -eq 1 ]; then
  if command -v xdg-open >/dev/null 2>&1; then
    nohup xdg-open "${HUB_URL}/" >/dev/null 2>&1 </dev/null &
  else
    fail_dialog "未找到 xdg-open，请手动在浏览器打开：${HUB_URL}/"
  fi
  if [ "$STARTED_NOW" -eq 0 ]; then
    echo "Reused running daemon and opened ${HUB_URL}/"
  fi
fi
