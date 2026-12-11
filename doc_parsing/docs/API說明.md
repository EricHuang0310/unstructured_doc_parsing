# 文件解析 API 說明

> 對象：要以程式呼叫文件解析服務的系統開發人員
> 服務位址：`http://10.13.60.113:25700`　　互動式文件（自動產生）：`http://10.13.60.113:25700/docs`
> 版本：1.0（2026-11-10）　　解析流程細節見 [解析流程技術說明](解析流程技術說明.md)

---

## 1. 概念

- **非同步**：上傳 → 查狀態 → 取結果 → 刪除。解析一份檔案可能從幾秒到 60 分鐘（大型郵件、簡報），不適合同步等待。
- **不存資料庫**：檔案與結果只暫存在服務的工作資料夾。**取完結果請呼叫 `delete`**；沒刪的話，完成後 24 小時自動清除。
- **不驗證身分**：`pid` 只是呼叫端標示（寫入紀錄用）。持有 `job_id`（32 碼隨機值）即可取得結果，請勿外流。
- **輸出格式由取結果時決定**：同一個工作可以分別取 `md` 與 `json`。
- 所有呼叫都是 `POST` ＋ JSON（上傳大檔可用 multipart），風格參考既有的 Melody API；差別是一律以 **`job_id`** 查詢，不用檔名，同名檔案不會互相覆蓋。

```
POST /api/v1/parse_upload（建議）或 /api/v1/parse ──▶ job_id
        │
        ▼
POST /api/v1/status  （每 2–5 秒輪詢，直到 finished=true）
        │
        ▼
POST /api/v1/result  format=md 或 json
        │
        ▼
POST /api/v1/delete
```

---

## 2. 端點

所有回應都有 `status`：成功為 `"ok"`，錯誤為 `"error"`（見 [第 4 節](#4-錯誤)）。

### 2.1 上傳並開始解析

兩種上傳方式，**建議用 multipart（`parse_upload`）**：

| | `parse_upload`（multipart，**建議**） | `parse`（base64 放在 JSON） |
|---|---|---|
| 傳輸量 | 原始大小 | 多 33%（100MB → 133MB） |
| 伺服器記憶體 | 分段寫入硬碟，幾乎不增加（實測上傳 81MB：69MB → 71MB） | 整份載入並解碼，100MB 檔案約需 350MB |
| 適合 | 一般情況，特別是大檔案 | 小檔案；只能送 JSON 的環境；沿用 Melody 寫法的程式 |

**`POST /api/v1/parse_upload`**（multipart）：欄位 `file`（檔案，檔名需含正確副檔名）、`pid`、`mode`。

```bash
curl -F "file=@規章.pdf" -F "pid=km_batch" -F "mode=auto" http://10.13.60.113:25700/api/v1/parse_upload
```

```python
requests.post(f"{api}/parse_upload", files={"file": open("規章.pdf", "rb")}, data={"pid": "km_batch"}, timeout=300)
```

**`POST /api/v1/parse`**（檔案以 base64 放在 JSON）

```json
{
  "pid": "km_batch",
  "file_name": "4-6 金融卡提領規定.pdf",
  "file_bs64": "JVBERi0xLjQK...",
  "mode": "auto"
}
```

| 欄位 | 必填 | 說明 |
|---|---|---|
| `file_name` | 是 | 檔名，**依副檔名決定解析方式**，請保留正確副檔名 |
| `file_bs64` | 是 | 檔案內容 base64（解碼後上限 100MB） |
| `pid` | 否 | 呼叫端標示 |
| `mode` | 否 | `auto`（預設，建議）/ `docling` / `vlm`：PDF 頁面的解析路線，見技術說明第 3 節 |

回應：

```json
{"status": "ok", "job_id": "a751281efb754081b19f9ecf9c149cdf", "job_status": "queued", "queue_position": 0}
```

### 2.2 查詢狀態

**`POST /api/v1/status`**　`{"job_id": "…"}`

```json
{
  "status": "ok",
  "job_id": "a751281e…",
  "pid": "km_batch",
  "file_name": "4-6 金融卡提領規定.pdf",
  "job_status": "running",
  "finished": false,
  "progress": {"done": 3, "total": 6, "failed": 0},
  "message": "解析附件 2/6：…",
  "queue_position": 0,
  "elapsed_sec": 12.4,
  "stop_reason": "",
  "error": "",
  "failed_pages": [],
  "warning_pages": []
}
```

**單筆失敗**：一頁（或一個附件、壓縮檔內的一個檔案）失敗時，其他照常完成，整份仍是 `done`。請檢查：

| 欄位 | 意義 | 建議處理 |
|---|---|---|
| `failed_pages` | 解析失敗、**沒有內容**的筆（序號同 JSON 的 `index`，從 1 起）；原因在該筆的 `note` | 不完整：重新送出，或人工確認 |
| `warning_pages` | 有內容但**可能不完整**：圖片描述失敗、輸出過長被截斷、圖表處理失敗、OCR 失敗等 | 看該筆 `note` 決定 |
| `progress.failed` | 失敗筆數 | |

狀態另有 `ocr_pages`：這份工作送 Azure OCR 的頁數（計費 NT$324.24 / 1000 頁）。

有 `failed_pages` 時 `result` 的 `partial` 為 `true`。Markdown 會在該頁標記註明「⚠ 解析失敗：原因」（不寫進內文）。

**解析完整度**（工作結束後才有）：程式讀原檔的文字逐頁比對解析結果（不用模型），狀態多了 `verify_summary`，JSON 結果每筆多了 `verify`：

```json
"verify_summary": {
  "ok": 40, "check": 2, "model": 8, "failed": 0, "na": 0,
  "coverage": 0.992, "src_chars": 35120, "check_pages": [7, 15],
  "text": "可驗證的 42 頁中，40 頁完整、2 頁請留意；8 頁為圖片或掃描內容（由模型描述，無法驗證）。文字還原率 99.2%（只計算有原文可比對的部分）"
}
```

| 每筆 `verify.status` | 意義 | 建議處理 |
|---|---|---|
| `ok` | 原文的字幾乎都在結果中（`coverage` 為還原率） | 不用處理 |
| `check` | 有原文找不到；`reason` 說明、`missing` 列出找不到的行 | 看 `missing`：頁首頁尾、附件圖示檔名可忽略，其他請人工確認 |
| `model` | 圖片、掃描頁：沒有原文可比對，內容由模型看圖描述 | 關鍵數字、日期請對照原檔 |
| `failed` / `na` | 解析失敗 / 不適用（郵件本文、壓縮檔清單、文字檔等） | |

詳細規則見 `解析流程技術說明.md` 13.2c。

| `job_status` | 意義 | `finished` | 可取結果 |
|---|---|---|---|
| `queued` | 排隊中（`queue_position`：前面還有幾份） | false | — |
| `running` | 處理中（`progress`：已處理 / 目前已知總數，總數會隨解析增加，例如郵件附件） | false | — |
| `done` | 完成 | true | ✅ 完整（有 `failed_pages` 時 `partial: true`） |
| `cancelled` | 已取消 | true | ✅ 已完成的部分（`partial: true`） |
| `timeout` | 超過每份 60 分鐘的上限 | true | ✅ 已完成的部分（`partial: true`） |
| `error` | 解析失敗（`error` 有原因） | true | ❌ |

輪詢建議每 2–5 秒一次。

### 2.3 取得結果

**`POST /api/v1/result`**　`{"job_id": "…", "format": "md"}`（`format`：`md` 或 `json`，預設 `json`）

```json
{
  "status": "ok",
  "job_id": "a751281e…",
  "file_name": "4-6 金融卡提領規定.pdf",
  "job_status": "done",
  "partial": false,
  "failed_pages": [],
  "warning_pages": [],
  "stop_reason": "",
  "format": "md",
  "api_version": "1.0",
  "content": "<!-- page 1 -->\n## 第六章 金融卡提領規定\n…"
}
```

- `format=md`：`content` 為整份 Markdown（分頁的文件以 `<!-- page N 標題 -->` 分隔）。
- `format=json`：`result` 為結構化結果，每頁（工作表、郵件本文、附件頁…）一筆：

```json
"result": {
  "file": "x.msg", "file_type": ".msg", "parsed_at": "2026-11-10T10:00:00+08:00",
  "mode": "auto", "kind": "paged", "page_count": 37,
  "pages": [
    {
      "index": 16,
      "source": ["附件二.msg", "簡便行文.pdf"],
      "source_page": 1,
      "title": "附件 2「附件二.msg」・附件 1「簡便行文.pdf」・第 1 頁",
      "route": "docling",
      "reason": "直式文字頁（圖片 1%）",
      "status": "done",
      "note": "圖片未描述（文字頁）",
      "meta": {},
      "content": "## 金融行銷處簡便行文表\n\n…"
    }
  ]
}
```

| 欄位 | 說明 |
|---|---|
| `source` | 內容來源檔路徑；空陣列＝上傳的檔案本身；郵件附件、壓縮檔內的檔案依層列出 |
| `source_page` | 在來源檔的頁碼（PDF 頁、投影片頁、工作表順序）；Word / 網頁 / 文字為 `null` |
| `route` | `docling` / `vlm` / `docx` / `excel` / `email` / `archive` |
| `status` | `done` / `error` / `cancelled`（取消或逾時時未處理的頁） |
| `note` | 備註（例如「⚠ VLM 輸出過長被截斷」需人工確認；完整清單見技術說明 13.3） |
| `meta` | 依類型：郵件表頭、Excel 工作表名稱、投影片編號等 |
| `content` | Markdown 內文（不截斷） |

### 2.4 取消

**`POST /api/v1/cancel`**　`{"job_id": "…"}` → 回傳同 `status`。

- 排隊中：立即取消。
- 處理中：目前步驟（一次 Docling 解析或一次模型呼叫）結束後停止；超過 2 分鐘仍未停止則強制中止。已完成的部分可用 `result` 取回。

### 2.5 刪除

**`POST /api/v1/delete`**　`{"job_id": "…"}` → `{"status": "ok", "job_id": "…", "deleted": true}`

刪除上傳檔、預覽圖與結果；處理中的會先強制中止。**取完結果請務必呼叫。**

### 2.6 服務狀態

**`GET /api/v1/health`**

```json
{"status": "ok", "api_version": "1.0", "queued": 0, "running": 1, "max_jobs": 5,
 "job_timeout_sec": 3600, "keep_hours": 24, "max_upload_mb": 100, "supported": [".7z", ".csv", "…"]}
```

---

## 3. 支援格式

PDF、Word（doc docx odt rtf）、簡報（ppt pptx odp）、Excel（xls xlsx xlsm ods）、郵件（eml msg，附件會遞迴解析）、
壓縮檔（zip 7z rar tar 系列、單檔 gz）、圖片、網頁、文字檔等，共約 60 種副檔名。
完整清單以 `GET /api/v1/health` 的 `supported` 為準；各格式的處理方式見技術說明第 2–10 節。音訊、影片不支援。

---

## 4. 錯誤

錯誤回應：

```json
{"status": "error", "error_code": "not_finished", "message": "工作尚未完成", "job_status": "running", "progress": {"done": 3, "total": 6}}
```

| HTTP | `error_code` | 情況 | 處理建議 |
|---|---|---|---|
| 400 | `unsupported_format` | 副檔名不支援 | 不要重試 |
| 400 | `bad_base64` | `file_bs64` 不是合法 base64 | 修正後重送 |
| 400 | `bad_request` | 其他參數錯誤（空檔案、mode 錯誤等） | 修正後重送 |
| 413 | `file_too_large` | 超過 100MB | 拆檔或改用其他方式 |
| 404 | `job_not_found` | job_id 不存在、已刪除或已過期 | 重新送出 |
| 409 | `not_finished` | 取結果時工作尚未完成 | 繼續輪詢 `status` |
| 422 | `file_encrypted` | 檔案已加密，無法解析（`message` 固定為「檔案已加密，無法解析」；PDF 開啟密碼、Office / ODF 文件密碼、加密壓縮檔） | 不要重試；請提供未加密的檔案 |
| 422 | `parse_failed` | 解析失敗（`message` 有原因，如檔案損毀） | 檢查檔案；通常重試無效 |
| 422 | （FastAPI 驗證錯誤，`detail`） | JSON 欄位缺漏或型別錯誤 | 修正請求 |

加密的檔案：`status` 回 `job_status: "error"`、`error: "檔案已加密，無法解析"`、`error_code: "file_encrypted"`；`result` 回 422 `file_encrypted`。
郵件附件或壓縮檔內的檔案加密時，整份仍為 `done`，該附件那一筆 `status: "error"`、`note: "檔案已加密，無法解析"`。

**連線中斷**（例如 `RemoteDisconnected`）：伺服器 keep-alive 為 75 秒；用戶端若重複使用閒置連線仍可能遇到，`status` / `result` / `cancel` / `delete` 可直接重送（`api_client.py` 已內建重試 3 次）。`parse` / `parse_upload` 重送會產生新工作。

連線失敗、HTTP 5xx、`status` 回應中 `error` 為「伺服器重啟，工作中斷，請重新送出」等屬暫時性問題，可重送。

---

## 5. 呼叫範例

### 5.1 Python（批次處理資料夾）

`doc_parsing/service/api_client.py`（只用 requests，可單獨複製使用）已實作上傳、輪詢、取 md / json、刪除，所有 HTTP 呼叫都有逾時，失敗的檔案列在最後：

```bash
python api_client.py D:/KM/規章 -o D:/KM/解析結果 --format both --pid km_batch
```

輸出檔名為「原檔名.md」「原檔名.json」（保留原副檔名，`a.pdf` 與 `a.docx` 不會互相覆蓋）。

最小範例：

```python
from api_client import ParseClient
c = ParseClient("http://10.13.60.113:25700", pid="km_batch")
job_id = c.submit(Path("規章.pdf"))
st = c.wait(job_id)                      # 輪詢到結束
if st["job_status"] != "error":
    md = c.result(job_id, "md")["content"]
    data = c.result(job_id, "json")["result"]
c.delete(job_id)
```

### 5.2 curl

```bash
U=http://10.13.60.113:25700/api/v1
JOB=$(curl -s -F "file=@規章.pdf" -F "pid=test" $U/parse_upload | jq -r .job_id)
curl -s -H 'Content-Type: application/json' -d "{\"job_id\":\"$JOB\"}" $U/status
curl -s -H 'Content-Type: application/json' -d "{\"job_id\":\"$JOB\",\"format\":\"md\"}" $U/result | jq -r .content > 規章.md
curl -s -H 'Content-Type: application/json' -d "{\"job_id\":\"$JOB\"}" $U/delete
```

> 若呼叫端環境有設 HTTP proxy，內部位址請加入 `no_proxy`（curl 可加 `--noproxy '*'`）。

---

## 6. 容量與限制

| 項目 | 值 | 說明 |
|---|---|---|
| 同時處理 | 5 份（`PARSE_MAX_JOBS`） | 其餘排隊，先到先處理 |
| 每份工作時間上限 | 60 分鐘（`PARSE_JOB_TIMEOUT`） | 超過回傳已完成部分，`job_status=timeout` |
| 檔案大小 | 100MB | |
| 結果保留 | 完成後 24 小時（`PARSE_KEEP_HOURS`） | 取完請 `delete` |
| 啟動成本 | 每份約 5 秒 | 每份工作在獨立子程序執行，需載入程式庫 |
| 共用模型服務 | 所有工作合計同時最多 6 個 Gemma / OCR 請求（`PARSE_VLM_SLOTS`） | 避免影響其他使用同一服務的系統 |

處理時間參考：純文字 PDF 每頁不到 1 秒；簡報、圖表、掃描頁（VLM）每頁約 3–15 秒，表格很長的頁可達 1 分鐘以上；大型郵件（多附件）數分鐘。

**伺服器重啟**：已完成的結果仍可取回；當時排隊中或處理中的工作會變成 `error`（「伺服器重啟，工作中斷，請重新送出」），需重新送出。
