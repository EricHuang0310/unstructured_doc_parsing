# 文件解析 MCP 服務說明（給其他 AI 代理 / 系統）

把 PDF、Word、Excel、PowerPoint、郵件（eml / msg，含附件）、壓縮檔、圖片、網頁、文字檔等轉成 Markdown / JSON。
與網頁版、批次 API 是同一套解析服務，共用排隊與同時處理上限（同時 5 份）。

## 連線

| 項目 | 值 |
|---|---|
| 協定 | MCP Streamable HTTP（無狀態，回應為 JSON） |
| 網址 | `http://10.13.60.113:25701/mcp` |
| 健康檢查 | `GET http://10.13.60.113:25701/health` |
| 驗證 | 無（內網使用）。`caller` 參數可填呼叫端系統名稱，只做紀錄 |
| 代理伺服器 | 請讓 `10.13.60.113` 不走代理（`NO_PROXY=10.13.60.113`） |

一般 MCP 用戶端設定（各框架寫法不同，重點是 URL 與傳輸方式）：

```json
{
  "mcpServers": {
    "doc-parsing": { "type": "http", "url": "http://10.13.60.113:25701/mcp" }
  }
}
```

## 工具

| 工具 | 參數 | 說明 |
|---|---|---|
| `parse_document` | `file_url` 或 `file_base64`（擇一）、`file_name`、`mode`（auto）、`wait_seconds`（30，最多 120）、`caller` | 送出檔案。在 `wait_seconds` 內完成就直接回完成狀態與目錄；否則回 `job_id` |
| `get_status` | `job_id` | 進度：`job_status`（queued / running / done / error / cancelled / timeout）、`finished`、`progress`、`failed_pages` / `warning_pages`、`next_step` |
| `get_outline` | `job_id` | 完成後的目錄：每一筆的標題、字數、狀態、備註 |
| `get_result` | `job_id`、`format`（md / json）、`pages`（例 `1-3,5`）、`offset`、`max_chars`（預設 20000，最多 100000） | 取內容；`next_offset` 不為 null 時用它當 `offset` 繼續取 |
| `cancel_job` | `job_id` | 取消；已完成的部分仍可取 |
| `delete_job` | `job_id` | 刪除伺服器上的檔案與結果（不刪也會在 24 小時後自動刪除） |
| `list_supported_formats` | — | 支援的副檔名、大小上限、時間上限 |

「一筆」是什麼：PDF / 簡報是一頁；Excel 是一個工作表；Word、網頁是整份一筆；郵件是本文與每個附件（附件是 PDF 時每頁一筆）；壓縮檔是清單加上每個檔案。

## 檔案怎麼給

| 方式 | 適用 | 限制 |
|---|---|---|
| `file_url` | 檔案放在 MCP 伺服器連得到的 http(s) 位置（檔案服務、物件儲存的下載連結） | 100MB；不允許連到本機 / 保留位址；轉址最多 3 次；檔名取自回應標頭或網址，副檔名不對時用 `file_name` 指定。**不接受 `file://` 或本機路徑**（例如 `/workspace/uploads/x.pptx`）：那是呼叫端機器上的檔案，解析伺服器讀不到，請改用 `file_base64` |
| `file_base64` | 程式化代理直接傳檔案內容 | 解碼後 30MB；`file_name` 必填 |
| HTTP API 上傳 | 更大的檔案或批次系統 | `POST http://10.13.60.113:25700/api/v1/parse_upload`（multipart，見 `API說明.md`），拿到的 `job_id` 可直接用本服務的 `get_status` / `get_result` |

**副檔名決定解析方式**，請確保檔名正確（例如「報表.xlsx」，而不是「download」）。

## 給 AI 代理串接：使用者的檔案怎麼送進來

### 先釐清：檔案在哪台機器

- 解析服務在 `10.13.60.113`，和你的代理**不在同一台機器（或容器）**。代理環境裡的路徑，例如 `/workspace/uploads/x.pptx`、`C:\...`、`file:///...`，解析伺服器都讀不到；放進 `file_url` 會回錯誤「file_url 是呼叫端本機的檔案路徑，解析伺服器讀不到…」。
- MCP 工具呼叫只能傳文字參數，**沒有網頁那種「上傳檔案」的通道**。網頁能上傳是因為瀏覽器幫你讀檔；接 MCP 時，讀檔這一步要由**代理端的程式**來做。

### 怎麼選

| 檔案在哪 | 用哪個方式 |
|---|---|
| 代理本機（使用者上傳給代理、代理下載下來的），≤ 30MB | `parse_document(file_base64=…, file_name=…)` |
| 代理本機，> 30MB（最多 100MB） | HTTP `parse_upload` 上傳拿 `job_id`，之後用 MCP 的 `get_status` / `get_outline` / `get_result` |
| 內部檔案服務 / 物件儲存，有解析伺服器下載得到的 http(s) 連結 | `parse_document(file_url=…)` |

### 重點：檔案內容不要經過 LLM

**不要**讓 LLM 自己在工具參數裡填 base64：1MB 的檔案就是約 140 萬個字元，會塞爆上下文，模型也抄不正確。

正確做法是在代理程式裡包一個**本地工具**（例如 `parse_local_file(path)`）：

1. LLM 只給檔案路徑
2. 程式讀檔、轉 base64、呼叫本服務的 `parse_document`（大檔走 HTTP 上傳），等到完成
3. 回給 LLM 的只有狀態與目錄（outline：有哪些頁、各多少字）
4. LLM 要看內容時，再呼叫 `get_result(job_id, pages=…)` 依需要取

也就是：本服務的 `get_status` / `get_outline` / `get_result` / `delete_job` 可以直接開放給 LLM；`parse_document` 傳本機檔案的部分由代理程式包起來，不要讓 LLM 直接填 `file_base64`。

### 範例（Python，`mcp` SDK 2.x）

已實測（pptx 走 base64、大檔走 HTTP 上傳都可）。其他語言或框架做法相同：讀檔 → base64 → 呼叫 `parse_document`。

```python
import asyncio
import base64
import json
import os
import sys

import requests
from mcp import Client

MCP_URL = "http://10.13.60.113:25701/mcp"
UPLOAD_URL = "http://10.13.60.113:25700/api/v1/parse_upload"
BASE64_LIMIT = 30 * 2**20          # MCP file_base64 上限（解碼後）


def _data(r) -> dict:
    """工具回傳 → dict；失敗時丟出錯誤訊息（格式「[error_code] 說明」）"""
    if r.is_error:
        raise RuntimeError(" ".join(getattr(c, "text", "") for c in r.content))
    d = r.structured_content if r.structured_content is not None else json.loads(r.content[0].text)
    return d.get("result", d) if isinstance(d, dict) and set(d) == {"result"} else d


async def parse_local_file(path: str, caller: str = "我的代理") -> dict:
    """給 LLM 用的本地工具：LLM 只給路徑，檔案內容由程式讀取送出，不經過 LLM。
    回傳解析狀態與目錄（outline）；內容再用 get_result 依需要取。"""
    name = os.path.basename(path)
    async with Client(MCP_URL, read_timeout_seconds=300) as c:
        if os.path.getsize(path) <= BASE64_LIMIT:
            with open(path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
            d = _data(await c.call_tool("parse_document", {
                "file_base64": b64, "file_name": name, "wait_seconds": 60, "caller": caller}))
        else:   # 超過 30MB：走 HTTP 上傳（最多 100MB），之後一樣用 MCP 查
            with open(path, "rb") as f:
                r = requests.post(UPLOAD_URL, files={"file": (name, f)}, data={"pid": f"mcp:{caller}"}, timeout=600)
            r.raise_for_status()
            d = {"job_id": r.json()["job_id"], "finished": False}
        while not d.get("finished"):
            await asyncio.sleep(10)
            d = _data(await c.call_tool("get_status", {"job_id": d["job_id"]}))
        if "outline" not in d and d.get("job_status") == "done":
            d["outline"] = _data(await c.call_tool("get_outline", {"job_id": d["job_id"]}))
        return d

```

`mcp` SDK 1.x 沒有 `Client`，改用 `mcp.client.streamable_http.streamablehttp_client` ＋ `ClientSession`（先 `initialize()`，再 `call_tool`），工具名稱與參數完全相同。

### 給代理的系統提示（可直接加進去）

```
使用者提供文件（PDF、Word、Excel、PowerPoint、郵件、壓縮檔、圖片等）要你閱讀時：
1. 呼叫 parse_local_file(path) 解析，不要自己讀檔或猜內容。
2. 依回傳的 outline 決定要看哪些頁，用 get_result(job_id, pages="…") 取內容；內容很長時依 next_offset 分段取，不要一次全取。
3. 回傳 job_status=error 且 error_code=file_encrypted：告訴使用者檔案有密碼，請提供未加密的版本，不要重試。
4. failed_pages / warning_pages 有值，或 get_outline 中某頁 verify.status 為 check（請留意，missing 列出原文有但結果找不到的文字）：那些頁的內容可能不完整，回答時說明。verify.status 為 model 的頁是模型看圖描述的，沒有原文可比對。
5. 圖片、流程圖、掃描頁的內容是視覺模型描述的，可能有誤；涉及金額、日期、條文等關鍵資訊時提醒使用者核對原檔。
```

### 解析完整度

`get_status` 有 `verify_summary`（整份摘要，`text` 可直接給使用者看）；`get_outline` 每頁有 `verify`：

| `status` | 意義 |
|---|---|
| `ok` | 原文的字幾乎都在結果中（`coverage` 還原率） |
| `check` | 請留意：`reason` 說明，`missing` 列出原文有、結果找不到的行（可能是頁首頁尾、附件圖示檔名，也可能是遺漏） |
| `model` | 圖片、掃描頁：內容由模型看圖描述，無法驗證 |
| `failed` / `na` | 解析失敗 / 不適用 |

## 典型流程

```
parse_document(file_url=…, caller="客服知識庫")
  ├─ 小檔案：回 job_status=done、outline（目錄）
  └─ 大檔案：回 job_id、job_status=queued/running
        └─ 每 10 秒以上 get_status(job_id)，直到 finished=true
get_outline(job_id) → 看有哪些頁、各多少字
get_result(job_id, pages="1-3") → 內容很長就依 next_offset 分段取
delete_job(job_id)
```

所需時間：純文字 PDF / Word / Excel 通常幾秒到一分鐘；簡報、掃描檔、圖多的檔案每頁要經過視覺模型，幾分鐘到數十分鐘不等（單份上限 60 分鐘）。

## 錯誤

工具失敗時回 MCP 錯誤，訊息格式 `[error_code] 說明`：

| error_code | 說明 | 處理 |
|---|---|---|
| `file_encrypted` | 檔案已加密，無法解析（PDF 開啟密碼、Office / ODF 文件密碼、加密壓縮檔） | 提供未加密的檔案；不要重試 |
| `unsupported_format` | 副檔名不支援 | 用 `list_supported_formats` 確認；檔名錯誤時用 `file_name` 指定 |
| `file_too_large` | 超過大小上限 | 拆檔或改用 HTTP API |
| `job_not_found` | 工作不存在、已刪除或超過 24 小時 | 重新送出 |
| `parse_failed` | 解析失敗（檔案損毀等） | 檢查檔案 |
| （無代碼）| 下載失敗、網址不允許、參數錯誤 | 依訊息修正 |

`job_status` 為 `cancelled` / `timeout` 時，`get_result` 回的是已完成的部分（`partial: true`）。
`done` 但有 `failed_pages`（某頁 / 某附件解析失敗、沒有內容）時同樣 `partial: true`，`next_step` 會提示；`warning_pages` 是可能不完整的筆（原因見 `get_outline` 的 `note`）。

## 內容的可信度

- 文字層、Word / Excel 的文字與表格、**程式讀出**的圖表數據（Excel、PowerPoint）與 Visio 流程：直接取自檔案，正確。
- 圖片、截圖、流程圖、掃描頁、簡報頁的內容：由視覺模型（Gemma）描述，可能有誤。輸出中會標示來源（例如「說明（模型依數據產生）」、「流程（程式從 Visio 連接線讀出）」）。

## 維運（服務端）

- 啟動 / 停止：`./serve_mcp.sh start|stop|restart|status`（解析 API `./serve.sh` 必須同時在執行）
- log：`/tmp/parse_server/mcp.log`
- 環境變數：`PARSE_API`（解析 API 位址，預設 `http://127.0.0.1:25700`）、`MCP_MAX_BASE64_MB`（30）、
  `MCP_URL_ALLOW_HOSTS`（只允許從這些主機下載，逗號分隔；預設不限）、`MCP_ALLOWED_HOSTS`（額外允許的 Host 標頭，例如 DNS 名稱 `parser.example.local:*`）
- 用其他主機名稱（非 `10.13.60.113`）連線時，要把它加進 `MCP_ALLOWED_HOSTS`，否則會被 DNS rebinding 保護擋下（HTTP 421）。
- 套件：`mcp` 2.3.0（Python SDK 2.x，`MCPServer`）。
