#!/usr/bin/env bash
# 文件解析 MCP 伺服器控制：./serve_mcp.sh start|stop|restart|status
# 連線 http://10.13.60.113:25701/mcp（Streamable HTTP），log 在 /tmp/parse_server/mcp.log
# 只是轉接層，解析 API（./serve.sh，埠 25700）必須同時在執行；不使用 GPU
set -u
cd "$(dirname "$0")"
PORT=25701
RUN=/tmp/parse_server
PID=$RUN/mcp.pid
LOG=$RUN/mcp.log
mkdir -p "$RUN"
PY=.venv/bin/python; [ -x "$PY" ] || PY=../.venv/bin/python          # macOS demo 機：uv sync 建在上一層
SETSID=$(command -v setsid || true)                                    # macOS 沒有 setsid
HOSTNAME_SHOWN=$([ "$(uname -s)" = Darwin ] && echo localhost || echo 10.13.60.113)

running() { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }

start() {
  if running; then echo "已在執行（PID $(cat "$PID")）"; return; fi
  $SETSID nohup "$PY" -m service.mcp_server --port $PORT > "$LOG" 2>&1 < /dev/null &
  echo $! > "$PID"
  for _ in $(seq 1 30); do
    curl -s --noproxy '*' -m 2 "http://127.0.0.1:$PORT/health" >/dev/null && { echo "已啟動：http://$HOSTNAME_SHOWN:$PORT/mcp（PID $(cat "$PID")）"; return; }
    sleep 1
  done
  echo "啟動失敗，請看 $LOG"; tail -20 "$LOG"; exit 1
}

stop() {
  if running; then kill "$(cat "$PID")"; sleep 2; running && kill -9 "$(cat "$PID")"; echo "已停止"; else echo "沒有在執行"; fi
  rm -f "$PID"
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) running && echo "執行中（PID $(cat "$PID")）http://$HOSTNAME_SHOWN:$PORT/mcp" || echo "沒有在執行" ;;
  *) echo "用法：$0 start|stop|restart|status"; exit 1 ;;
esac
