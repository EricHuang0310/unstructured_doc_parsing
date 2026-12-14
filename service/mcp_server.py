"""
文件解析 MCP 伺服器（Streamable HTTP）：讓行內其他 AI 代理透過 MCP 呼叫文件解析服務

只是轉接層：所有解析都交給既有的解析 API（parse_server.py，預設 http://127.0.0.1:25700），
排隊、同時處理上限、逾時、取消、24 小時後自動刪除等機制與網頁 / 批次共用。

連線：http://10.13.60.113:25701/mcp（Streamable HTTP，無狀態；健康檢查 GET /health）
啟動：./serve_mcp.sh start|stop|restart|status

工具（典型流程：parse_document → get_status（直到 finished）→ get_outline → get_result（分段取））
  parse_document   送出檔案（file_url 或 file_base64 擇一），最多等 wait_seconds 秒；回 job_id 與狀態
  get_status       查進度
  get_outline      完成後的目錄：每頁 / 每筆的標題、字數、狀態（決定要取哪幾頁）
  get_result       取內容（md / json），可指定頁碼與字數範圍，用 next_offset 接著取
  cancel_job       取消
  delete_job       刪除伺服器上的檔案與結果（不刪也會在 24 小時後自動刪除）
  list_supported_formats

檔案怎麼給：
  file_url     伺服器自己下載（http / https；不允許連到本機、保留位址；可用 MCP_URL_ALLOW_HOSTS 限定主機）
  file_base64  程式化代理直接傳內容（解碼後最多 MCP_MAX_BASE64_MB，預設 30MB）
  更大的檔案：先用 HTTP API（POST /api/v1/parse_upload，multipart）上傳，再用這裡的 get_status / get_result 處理同一個 job_id

結果可能非常大（實測一份 Word 1,800 萬字），所以 get_result 一次最多回 MAX_CHARS_LIMIT 字。
無驗證（與解析 API 相同的決定）；呼叫者可在 caller 填系統名稱，會記在工作的 pid 上（只是標籤）。
"""
import argparse
import base64
import binascii
import ipaddress
import json
import os
import re
import socket
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlparse

import requests
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

API = os.environ.get("PARSE_API", "http://127.0.0.1:25700").rstrip("/") + "/api/v1"
PROXIES = {"http": None, "https": None}           # 行內服務不走代理
MAX_BASE64_MB = float(os.environ.get("MCP_MAX_BASE64_MB", 30))
URL_ALLOW_HOSTS = [h.strip().lower() for h in os.environ.get("MCP_URL_ALLOW_HOSTS", "").split(",") if h.strip()]
DOWNLOAD_TIMEOUT = 120
MAX_WAIT_SECONDS = 120
DEFAULT_MAX_CHARS = 20_000
MAX_CHARS_LIMIT = 100_000
RESULT_CACHE = 8                                  # 記住最近幾份完整結果（大結果不用每次重抓）

INSTRUCTIONS = """文件解析服務：把 PDF、Word、Excel、PowerPoint、郵件（eml/msg，含附件）、壓縮檔、圖片、網頁、文字檔等轉成 Markdown / JSON。
用法：
1. parse_document 送出檔案（file_url 或 file_base64 擇一）。本機檔案（例如 /workspace/uploads/x.pptx）伺服器讀不到，請讀出內容用 file_base64，並填 file_name。小檔案通常在 wait_seconds 內完成；沒完成就回 job_id。
2. 沒完成時用 get_status 查進度（大檔案可能要幾分鐘到二十幾分鐘，請間隔 10 秒以上再查）。
3. finished=true 後，先用 get_outline 看有哪些頁 / 工作表 / 附件與各自字數，再用 get_result 取需要的頁；內容長時依 next_offset 分段取。
4. job_status 為 error 時看 error / error_code（file_encrypted＝檔案有密碼，無法解析；請改提供未加密的檔案）。
5. 用完可呼叫 delete_job；不刪也會在 24 小時後自動刪除。
注意：圖片、流程圖、掃描頁的內容是由視覺模型描述的，可能有誤；「程式讀出」的圖表數據與 Visio 流程則保證正確。"""

server = MCPServer(name="doc-parsing", title="文件解析", instructions=INSTRUCTIONS, version="1.0")
_session = requests.Session()
_cache: OrderedDict[str, dict] = OrderedDict()
_cache_lock = threading.Lock()


# ---------------------------------------------------------------- 呼叫解析 API

def _api(path: str, timeout: float = 60, retries: int = 2, **kw) -> dict:
    for attempt in range(retries + 1):
        try:
            r = _session.post(f"{API}/{path}", proxies=PROXIES, timeout=timeout, **kw)
            break
        except requests.ConnectionError as e:
            if attempt == retries:
                raise ToolError(f"解析服務連線失敗：{e}") from e
            time.sleep(1 + attempt)
    try:
        data = r.json()
    except ValueError as e:
        raise ToolError(f"解析服務回應異常（HTTP {r.status_code}）") from e
    if r.status_code >= 400:
        code = data.get("error_code") or str(r.status_code)
        msg = data.get("message") or data.get("detail") or r.text
        raise ToolError(f"[{code}] {msg}")
    return data


def _status(job_id: str) -> dict:
    st = _api("status", json={"job_id": job_id})
    out = {k: st.get(k) for k in ("job_id", "file_name", "job_status", "finished", "progress", "message",
                                  "queue_position", "elapsed_sec", "stop_reason", "error", "error_code",
                                  "failed_pages", "warning_pages", "verify_summary")}
    if not st["finished"]:
        out["next_step"] = "尚未完成：稍後（10 秒以上）再呼叫 get_status"
    elif st["job_status"] == "error":
        out["next_step"] = "解析失敗，見 error / error_code"
    else:
        out["next_step"] = "已完成：呼叫 get_outline 看目錄，再用 get_result 取內容" + (
            "（取消或逾時：只有已完成的部分）" if st["job_status"] != "done" else "") + (
            f"；注意第 {st['failed_pages']} 筆解析失敗、沒有內容" if st.get("failed_pages") else "") + (
            f"；第 {st['warning_pages']} 筆可能不完整（見 get_outline 的 note）" if st.get("warning_pages") else "") + (
            f"；完整度檢查：第 {st['verify_summary']['check_pages']} 筆請留意（見 get_outline 的 verify）"
            if (st.get("verify_summary") or {}).get("check_pages") else "")
    return out


def _result(job_id: str) -> dict:
    """完整 JSON 結果（已完成的工作不會再變，快取最近幾份）"""
    with _cache_lock:
        if job_id in _cache:
            _cache.move_to_end(job_id)
            return _cache[job_id]
    data = _api("result", timeout=600, json={"job_id": job_id, "format": "json"})
    res = data["result"]
    res["_partial"], res["_stop_reason"] = data.get("partial", False), data.get("stop_reason", "")
    with _cache_lock:
        _cache[job_id] = res
        while len(_cache) > RESULT_CACHE:
            _cache.popitem(last=False)
    return res


# ---------------------------------------------------------------- 檔案來源

def _check_url(url: str) -> None:
    """只允許 http / https；不允許連到本機、保留、連結本地位址（避免被拿來存取伺服器本身的服務）"""
    u = urlparse(url)
    if u.scheme == "file" or (not u.scheme and url.startswith(("/", "~", "."))) or re.match(r"^[A-Za-z]:[\\/]", url):
        # 呼叫端本機的路徑：解析服務在另一台機器，讀不到（也不能開放讀伺服器本機檔案）
        raise ToolError("file_url 是呼叫端本機的檔案路徑，解析伺服器讀不到。"
                        "請讀出檔案內容改用 file_base64 傳送（同時填 file_name，例如「說明.pptx」），"
                        "或提供伺服器可下載的 http(s) 網址")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ToolError("file_url 必須是 http:// 或 https:// 網址；本機檔案請改用 file_base64")
    host = u.hostname.lower()
    if URL_ALLOW_HOSTS and host not in URL_ALLOW_HOSTS:
        raise ToolError(f"file_url 的主機 {host} 不在允許清單（MCP_URL_ALLOW_HOSTS）")
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(host, u.port or (443 if u.scheme == "https" else 80))}
    except socket.gaierror as e:
        raise ToolError(f"無法解析主機 {host}") from e
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
            raise ToolError(f"file_url 不允許連到 {ip}")


def _name_from_response(r: requests.Response, url: str) -> str:
    cd = r.headers.get("content-disposition", "")
    m = re.search(r"filename\*\s*=\s*[^']*''([^;]+)", cd) or re.search(r'filename\s*=\s*"?([^";]+)"?', cd)
    name = unquote(m.group(1)) if m else unquote(Path(urlparse(url).path).name)
    return Path(name.replace("\\", "/")).name


def _download(url: str, max_bytes: int, tmp: Path) -> tuple[str, Path]:
    """下載到暫存檔；轉址最多 3 次，每一跳都重新檢查網址"""
    for _ in range(4):
        _check_url(url)
        r = _session.get(url, stream=True, timeout=DOWNLOAD_TIMEOUT, proxies=PROXIES, allow_redirects=False)
        if 300 <= r.status_code < 400 and r.headers.get("location"):
            url = requests.compat.urljoin(url, r.headers["location"])
            r.close()
            continue
        break
    else:
        raise ToolError("轉址次數過多")
    try:
        if r.status_code != 200:
            raise ToolError(f"下載失敗：HTTP {r.status_code}")
        name = _name_from_response(r, url)
        path = tmp / "download"
        n = 0
        with open(path, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                n += len(chunk)
                if n > max_bytes:
                    raise ToolError(f"檔案超過上限 {max_bytes / 2**20:.0f}MB")
                f.write(chunk)
    finally:
        r.close()
    return name, path


def _health() -> dict:
    r = _session.get(f"{API}/health", proxies=PROXIES, timeout=10)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------- 工具

@server.tool()
def parse_document(file_url: str = "", file_base64: str = "", file_name: str = "",
                   mode: Literal["auto", "docling", "vlm"] = "auto", wait_seconds: int = 30,
                   caller: str = "") -> dict:
    """送出一份文件解析。file_url 與 file_base64 擇一。
    file_url：解析伺服器可下載的 http(s) 網址；檔名取自回應標頭或網址，可用 file_name 覆蓋（副檔名決定解析方式）。
      不接受 file:// 或本機路徑（伺服器在另一台機器，讀不到你的檔案）——本機檔案請用 file_base64。
    file_base64：檔案內容 base64（解碼後最多 30MB），此時 file_name 必填，例如「報表.xlsx」。
    mode：只影響 PDF 的逐頁分流，一般用 auto。
    wait_seconds：最多等幾秒（0–120）；在這段時間內完成就直接回完成狀態，否則回 job_id 讓你之後用 get_status 查。
    caller：呼叫端系統名稱（只做紀錄）。"""
    if bool(file_url) == bool(file_base64):
        raise ToolError("file_url 與 file_base64 必須擇一提供")
    health = _health()
    max_bytes = int(health.get("max_upload_mb", 100) * 2**20)
    with tempfile.TemporaryDirectory(prefix="mcp_up_") as tmp:
        tmp = Path(tmp)
        if file_url:
            name, path = _download(file_url, max_bytes, tmp)
            name = file_name or name
        else:
            if not file_name:
                raise ToolError("使用 file_base64 時 file_name 必填（副檔名決定解析方式）")
            limit = min(max_bytes, int(MAX_BASE64_MB * 2**20))
            if len(file_base64) * 3 // 4 > limit:
                raise ToolError(f"file_base64 解碼後超過 {limit / 2**20:.0f}MB；大檔案請改用 file_url 或 HTTP API 上傳")
            try:
                data = base64.b64decode(re.sub(r"\s+", "", file_base64), validate=True)
            except (binascii.Error, ValueError) as e:
                raise ToolError("file_base64 不是合法的 base64") from e
            name, path = file_name, tmp / "upload"
            path.write_bytes(data)
        if not name or not Path(name).suffix:
            raise ToolError("無法判斷檔名或副檔名，請用 file_name 指定（例如「報表.pdf」）")
        with open(path, "rb") as f:
            job = _api("parse_upload", timeout=600, files={"file": (Path(name).name, f)},
                       data={"pid": f"mcp:{caller}" if caller else "mcp", "mode": mode})
    job_id = job["job_id"]
    deadline = time.time() + max(0, min(wait_seconds, MAX_WAIT_SECONDS))
    st = _status(job_id)
    while not st["finished"] and time.time() < deadline:
        time.sleep(min(3, max(0.5, deadline - time.time())))
        st = _status(job_id)
    if st["finished"] and st["job_status"] != "error":
        st["outline"] = _outline(job_id)
    return st


@server.tool()
def get_status(job_id: str) -> dict:
    """查詢解析進度。finished=true 表示結束（done / error / cancelled / timeout）；progress 為已完成 / 總筆數。"""
    return _status(job_id)


def _short_verify(v: dict) -> dict:
    """目錄用的完整度：ok 完整 / check 請留意（附原因與找不到的原文）/ model 由模型描述、無法驗證 / failed / na"""
    out = {k: v[k] for k in ("status", "coverage", "reason", "partial") if k in v}
    if v.get("status") == "check" and v.get("missing"):
        out["missing"] = v["missing"]
    return out


def _outline(job_id: str) -> dict:
    res = _result(job_id)
    pages = [{"page": i, "title": p.get("title") or "", "status": p.get("status"), "chars": len(p.get("content") or ""),
              "route": p.get("route"), "note": p.get("note") or "", "verify": _short_verify(p.get("verify") or {})}
             for i, p in enumerate(res.get("pages", []), 1)]
    return {"file_name": res.get("file"), "kind": res.get("kind"),
            "pages_total": len(pages), "total_chars": sum(p["chars"] for p in pages),
            "verify_summary": res.get("verify_summary"),
            "partial": res["_partial"], "stop_reason": res["_stop_reason"], "pages": pages}


@server.tool()
def get_outline(job_id: str) -> dict:
    """已完成工作的目錄：每一筆（PDF / 簡報的頁、Excel 的工作表、郵件本文與附件、壓縮檔內的檔案）的標題、字數、狀態與備註。
    用它決定 get_result 要取哪幾頁。"""
    st = _status(job_id)
    if not st["finished"]:
        raise ToolError("工作尚未完成，請稍後再呼叫 get_status")
    if st["job_status"] == "error":
        raise ToolError(f"[{st.get('error_code') or 'parse_failed'}] {st.get('error')}")
    return _outline(job_id)


def _page_set(spec: str, total: int) -> list[int]:
    if not spec.strip():
        return list(range(1, total + 1))
    out = []
    for part in spec.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            out += list(range(min(a, b), max(a, b) + 1))
        elif part.isdigit():
            out.append(int(part))
        else:
            raise ToolError(f"pages 格式錯誤：{part}（例：1-3,5）")
    return [p for p in dict.fromkeys(out) if 1 <= p <= total]


@server.tool()
def get_result(job_id: str, format: Literal["md", "json"] = "md", pages: str = "",
               offset: int = 0, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    """取解析結果。
    format：md（Markdown，每頁前有 <!-- page N 標題 --> 標記）或 json（每頁一筆：page、title、content、status、note…）。
    pages：只取這些頁，例如「1-3,5」；空白為全部。頁碼見 get_outline。
    offset / max_chars：內容很長時分段取（max_chars 最多 100000）；回傳 next_offset 不為 null 時，用它當 offset 繼續取。"""
    st = _status(job_id)
    if not st["finished"]:
        raise ToolError("工作尚未完成，請稍後再呼叫 get_status")
    if st["job_status"] == "error":
        raise ToolError(f"[{st.get('error_code') or 'parse_failed'}] {st.get('error')}")
    res = _result(job_id)
    all_pages = res.get("pages", [])
    chosen = _page_set(pages, len(all_pages))
    if format == "md":
        if res.get("kind") == "flow" and len(all_pages) == 1:
            text = all_pages[0].get("content") or ""
        else:
            text = "\n\n".join(f"<!-- page {n}{' ' + all_pages[n - 1]['title'] if all_pages[n - 1].get('title') else ''} -->\n"
                               f"{all_pages[n - 1].get('content') or ''}" for n in chosen)
    else:
        text = json.dumps([dict(all_pages[n - 1], page=n) for n in chosen], ensure_ascii=False, indent=1)
    max_chars = max(1000, min(max_chars, MAX_CHARS_LIMIT))
    offset = max(0, offset)
    chunk = text[offset:offset + max_chars]
    end = offset + len(chunk)
    return {"job_id": job_id, "format": format, "pages": chosen if pages.strip() else "all",
            "total_chars": len(text), "offset": offset, "next_offset": end if end < len(text) else None,
            "partial": res["_partial"], "stop_reason": res["_stop_reason"], "content": chunk}


@server.tool()
def cancel_job(job_id: str) -> dict:
    """取消排隊中或執行中的工作；已完成的部分仍可取。"""
    return _api("cancel", json={"job_id": job_id})


@server.tool()
def delete_job(job_id: str) -> dict:
    """刪除伺服器上的檔案與結果（不刪也會在 24 小時後自動刪除）。"""
    with _cache_lock:
        _cache.pop(job_id, None)
    return _api("delete", json={"job_id": job_id})


@server.tool()
def list_supported_formats() -> dict:
    """支援的副檔名、檔案大小上限與每份的時間上限。"""
    h = _health()
    return {"supported": h.get("supported"), "max_upload_mb": h.get("max_upload_mb"),
            "max_base64_mb": min(MAX_BASE64_MB, h.get("max_upload_mb", 100)),
            "job_timeout_sec": h.get("job_timeout_sec"), "max_concurrent_jobs": h.get("max_jobs")}


@server.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    try:
        h = _health()
        return JSONResponse({"status": "ok", "parse_api": API, "queued": h.get("queued"), "running": h.get("running")})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"status": "error", "parse_api": API, "error": str(e)}, status_code=503)


def main() -> None:
    ap = argparse.ArgumentParser(description="文件解析 MCP 伺服器（Streamable HTTP）")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=25701)
    args = ap.parse_args()
    hosts = ["127.0.0.1:*", "localhost:*", "10.13.60.113:*", f"{socket.gethostname()}:*"]
    hosts += [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    server.run("streamable-http", host=args.host, port=args.port, stateless_http=True, json_response=True,
               max_request_body_size=int((MAX_BASE64_MB * 4 / 3 + 2) * 2**20),
               transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                                                            allowed_origins=[f"http://{h}" for h in hosts]))


if __name__ == "__main__":
    main()
