#!/usr/bin/env bash
# 文件解析網頁控制：./serve.sh start|stop|restart|status
#
# 同一支腳本兩個平台都能用（2026-11-27 起在 Windows 本機開發）：
#   Linux（DGX）    python：.venv/bin/python               工作資料夾 /tmp/parse_server          網址 http://10.13.60.113:25700（GPU 1）
#   Windows（Git Bash）python：../.venv/Scripts/python.exe（uv 專案環境）  工作資料夾 D:/code/tmp/parse_server  網址 http://localhost:25700
#   macOS（demo 機）   python：.venv/bin/python，沒有就用 ../.venv/bin/python（uv sync）  工作資料夾 /tmp/parse_server  網址 http://localhost:25700
#                      預設只聽 127.0.0.1（筆電常在外部網路）；Gemma / OCR 走雲端 API（金鑰在 .env），PARSE_VLM_SLOTS 預設 2
# log 在工作資料夾的 server.log（Windows 另有 server.err.log）
# 可用環境變數覆蓋：PARSE_PORT、PARSE_HOST（預設 0.0.0.0，所有網卡都聽）、PARSE_ROOT
set -u
cd "$(dirname "$0")"
PORT=${PARSE_PORT:-25700}

MAC=0
case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*) WIN=1 ;;
  Darwin*) WIN=0; MAC=1 ;;
  *) WIN=0 ;;
esac

if [ $WIN = 1 ]; then
  PY=$(cd .. && pwd -W)/.venv/Scripts/python.exe
  RUN=${PARSE_ROOT:-$(cd ../.. && pwd -W)/tmp/parse_server}
  HOST=${PARSE_HOST:-0.0.0.0}
  URL=http://localhost:$PORT
elif [ $MAC = 1 ]; then
  PY=.venv/bin/python; [ -x "$PY" ] || PY=../.venv/bin/python
  RUN=${PARSE_ROOT:-/tmp/parse_server}
  HOST=${PARSE_HOST:-127.0.0.1}
  URL=http://localhost:$PORT
  export PARSE_VLM_SLOTS=${PARSE_VLM_SLOTS:-2}   # 雲端 API 有速率限制，別同時送太多
else
  PY=.venv/bin/python
  RUN=${PARSE_ROOT:-/tmp/parse_server}
  HOST=${PARSE_HOST:-0.0.0.0}
  URL=http://10.13.60.113:$PORT
fi
export PARSE_ROOT=$RUN   # HF_HUB_OFFLINE 由程式判斷：有 .venv/docling_models 才離線
PID=$RUN/server.pid
LOG=$RUN/server.log
mkdir -p "$RUN"

alive() {   # 依 PID 檢查程序是否還在
  if [ $WIN = 1 ]; then
    tasklist //FI "PID eq $1" //NH 2>/dev/null | grep -qw "$1"
  else
    kill -0 "$1" 2>/dev/null
  fi
}

running() { [ -f "$PID" ] && alive "$(cat "$PID")"; }

launch() {
  if [ $WIN = 1 ]; then
    # Start-Process：與這個終端機脫鉤（關掉 Git Bash 視窗服務仍在），並取得 Windows 的 PID。
    # PID 由 PowerShell 直接寫檔：不能用管線接輸出——服務程序會繼承管線，管線永遠不會結束，start 就卡住
    PYTHONUTF8=1 powershell -NoProfile -Command "\$p = Start-Process -FilePath '$PY' \
      -ArgumentList '-m','service.parse_server','--host','$HOST','--port','$PORT' \
      -WorkingDirectory '$(pwd -W)' -WindowStyle Hidden -PassThru \
      -RedirectStandardOutput '$LOG' -RedirectStandardError '$RUN/server.err.log'; \
      [IO.File]::WriteAllText('$RUN/server.pid', [string]\$p.Id)" > /dev/null 2>&1 < /dev/null
  elif [ $MAC = 1 ]; then
    # macOS 沒有 setsid；解析子程序在 job_runner 裡自己 os.setsid()，強制中止照樣整組結束
    nohup "$PY" -m service.parse_server --host "$HOST" --port "$PORT" > "$LOG" 2>&1 < /dev/null &
    echo $! > "$PID"
  else
    CUDA_VISIBLE_DEVICES=1 setsid nohup "$PY" -m service.parse_server --host "$HOST" --port "$PORT" \
      > "$LOG" 2>&1 < /dev/null &
    echo $! > "$PID"
  fi
}

start() {
  if running; then echo "已在執行（PID $(cat "$PID")）$URL"; return; fi
  launch
  for _ in $(seq 1 60); do
    curl -s --noproxy '*' -m 2 "http://localhost:$PORT/api/health" >/dev/null && { echo "已啟動：${URL}（PID $(cat "$PID")）"; return; }
    running || break
    sleep 1
  done
  echo "啟動失敗，請看 $LOG"; tail -20 "$LOG"; [ $WIN = 1 ] && tail -20 "$RUN/server.err.log"; exit 1
}

stop() {
  if ! running; then echo "沒有在執行"; rm -f "$PID"; return; fi
  if [ $WIN = 1 ]; then
    # /T：連同解析子程序、LibreOffice 一起結束（處理中的工作在下次啟動時標成「伺服器重啟，工作中斷」）
    taskkill //T //F //PID "$(cat "$PID")" >/dev/null 2>&1
  else
    kill "$(cat "$PID")"; sleep 2; running && kill -9 "$(cat "$PID")"
  fi
  echo "已停止"
  rm -f "$PID"
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; sleep 1; start ;;
  status) running && echo "執行中（PID $(cat "$PID")）$URL" || echo "沒有在執行" ;;
  *) echo "用法：$0 start|stop|restart|status"; exit 1 ;;
esac
