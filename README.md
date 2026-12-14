# 文件解析（doc_parsing）

銀行內部知識文件轉 Markdown 的解析流程與實驗紀錄（2026-11-04 整理）。

> **技術人員請先看 [`docs/解析流程技術說明.md`](docs/解析流程技術說明.md)**：每種文件在什麼情況走哪條路線、門檻值、備註意義、疑難排解。
> **系統要以程式呼叫解析服務，請看 [`docs/API說明.md`](docs/API說明.md)**（範例程式 `service/api_client.py`）。
> **系統邊界、術語與規則出處，請看 [`docs/領域地圖.md`](docs/領域地圖.md)**（DDD 戰略設計；拆分 `pipeline.py` 的依據）。
> 本 README 偏實驗紀錄與歷程。

**限制**：不能使用中國模型（含 PP-OCR、PaddleOCR-VL、MinerU、Qwen 系等）；
Qwen 等中國模型微調的衍生模型（olmOCR、Chandra、Nanonets）是否也禁止，尚待法遵確認，目前一律不用。

## 〇、本機 Demo 版（Mac，雲端 API）

這個版本可以在沒有 GPU、連不到行內服務的 Mac（Apple Silicon）上 demo。行內的模型都改用雲端 API，其他解析流程不變。

> ⚠ 文件頁面的圖片會送到 Google 和 NVIDIA 的雲端。**demo 請用不機密的文件。**

### 安裝與啟動

```bash
# 1. 系統工具
brew install --cask libreoffice
brew install p7zip

# 2. Python 環境（在 repo 根目錄執行，會建立 .venv）
uv sync

# 3. 金鑰：在 repo 根目錄建立 .env（已在 .gitignore，不會上傳）
cat > .env <<'EOF'
GEMINI_API_KEY=你的 Google AI Studio 金鑰
NVIDIA_API_KEY=你的 build.nvidia.com 金鑰
EOF

# 4. 啟動（Mac 自動改聽 127.0.0.1、不用 CUDA）
./serve.sh start      # 網頁：http://localhost:25700
./serve.sh restart    # 改了程式或 .env 之後要重啟
```

Docling 的模型（版面、TableFormer）第一次執行時自動從 Hugging Face 下載。如果 `.venv/docling_models/` 存在，就改用本機模型並離線執行（同行內環境）。

### 和行內版的差異

| 用途 | 行內 | Demo |
|---|---|---|
| 看圖、整理結構 | Gemma 4 31B（內部 vLLM） | **Google AI Studio** `gemma-4-31b-it`；遇到 503（服務忙）改用 `gemma-4-26b-a4b-it` 10 分鐘 |
| 文字 OCR | Azure Document Intelligence / Nemotron（25634） | **NVIDIA 雲端 Nemotron OCR v2** |
| 表格 | Nemotron 3.5 Parse（25633，經 25634 合併） | **NVIDIA 雲端 Nemotron 3.5 Parse**，合併方式照 25634（見下方） |
| Docling 模型 | `.venv/docling_models`（離線） | 線上下載 |

**OCR 與表格的合併方式**（`inference/vlm_common.py`，照行內 `ocr_merged` 的作法）：
1. 文字 OCR 和整頁 Parse 同時送出
2. Parse 找到表格後，依表格位置裁圖再送一次，兩次結果欄數相同、文字相似度 ≥ 0.8 才用裁圖版本（double mode、guarded）
3. 表格經 `inference/parse_tables.py`（複製自 OCR-service-code `postproc/parse_tables.py`）後處理，轉成 Markdown
4. 一行文字有 ≥ 50% 面積落在表格內，就算是表格的一部分。表格插在它第一行的位置，其他行刪除；沒對到位置的表格放在最後
5. 表格步驟失敗時只用文字 OCR，不影響整頁

**圖片參數的差異**（頁面轉圖一樣是 300 dpi，其他 DPI 設定也沒變）：

| | 行內 | Demo |
|---|---|---|
| Gemma 每張圖的 token | `max_soft_tokens=1120` | **固定約 260**。AI Studio 不接受 `mm_processor_kwargs`（400），`mediaResolution` 調高也沒有作用，小字錯誤可能比行內多 |
| OCR 輸入 | 整張 300 dpi PNG | NVIDIA 內嵌圖片上限為 base64 18 萬字元。超過時在空白列把頁面切成橫條（灰階，解析度不變），必要時改用 JPEG 品質 90 / 75 |
| 表格輸入 | 原圖，含方向校正 | 縮到 1664×2048 以內（官方建議上限），**沒有方向校正** |
| 勾選框 | Azure 會輸出 □ / ☑ | 雲端 OCR 不輸出勾選框，Parse 會把 ☑ 讀成 □ |

**Gemma 的思考模式**：AI Studio 上的 Gemma 4 預設會先思考，一頁約 98 秒，還會在輸出中留下 `<thought>`。Demo 版送 `reasoning_effort: "minimal"` 關閉思考，一頁約 5 秒。`none` / `low` / `thinkingBudget: 0` 都會回 400。

### 環境變數

| 變數 | 預設 | 說明 |
|---|---|---|
| `GEMINI_API_KEY` | — | 有設定就用 AI Studio，沒設定就連行內 vLLM |
| `NVIDIA_API_KEY` | — | 有設定時 OCR 預設用 NVIDIA 雲端 |
| `PARSE_OCR` | `nvidia`（有 NVIDIA 金鑰時）/ `azure` | OCR 後端：`nvidia`、`azure`、`nemotron` |
| `PARSE_NVIDIA_TABLES` | `1` | `0`：不呼叫 Parse，只做文字 OCR |
| `PARSE_VLM_MODEL` / `PARSE_VLM_FALLBACK` | `gemma-4-31b-it` / `gemma-4-26b-a4b-it` | AI Studio 的主要模型和遇到 503 時的備援模型 |
| `PARSE_VLM_THINKING` | `minimal` | 傳給 `reasoning_effort`；`default`：不傳，讓模型思考 |
| `PARSE_VLM_SLOTS` | Mac 上 `2` | Gemma / OCR 同時呼叫的上限，避免超過免費額度 |

`.env` 只補上還沒設定的變數；終端機已經 `export` 的值優先。

## 一、整體架構

```
              ┌─ doc / docx ──▶ 接受修訂 ─▶ Docling 讀 XML ─▶ 內嵌圖片：OCR + Gemma
              │
文件 ─ 分流 ──┼─ PDF：純文字頁（規章、手冊）──▶ Docling（版面 + TableFormer，不做 OCR）
              │
              ├─ PDF：圖表 / 流程圖 / 簡報 / 掃描頁 ──▶ 整頁：文字層 + OCR + Gemma
              │
              ├─ 圖片檔 ──▶ 整頁：OCR + Gemma
              │
              ├─ ppt / pptx ──▶ LibreOffice 轉 PDF ──▶ 每張投影片整頁 VLM ＋ 備忘稿
              │
              ├─ xls / xlsx ──▶ Docling 逐工作表轉 Markdown 表格
              │
              ├─ eml / msg ──▶ 表頭 + 本文 ＋ 每個附件遞迴走本流程
              │
              └─ 網頁、文字、epub、iWork、afp… ──▶ Docling 直接讀
                                        │
                                        ▼
                     後處理（標題、清理）─▶ 切 chunk   ← 尚未實作
```

## 二、各格式處理方式

### doc / docx

| 步驟 | 工具 | 原因 |
|---|---|---|
| `.doc` → `.docx` | LibreOffice（`doc2docx.py`） | 修訂要在 docx 階段才能接受（新版 Docling 雖可直接吃 .doc，但有修訂時不行） |
| 接受追蹤修訂 | `accept_revisions.py` | Docling 讀不到**表格內**的修訂（實測只讀到 6.4%）；一般段落已可讀到 |
| 解析 | Docling | 直接讀 XML，無 OCR 錯字，召回約 97–99%；合併儲存格會填入每一列 |
| 內嵌圖片 | `vlm_pictures.py`（OCR + Gemma） | 描述寫回圖片原位置（含表格儲存格內）；短邊 < 64px 的圖示略過 |
| 表單型 Word | `form_docx.py` | PDF 轉成、文字方塊拼成的申請書（依頁面定位物件 ≥ 50、文字方塊 ≥ 5、方塊內文字 ≥ 30%）：Docling 會把欄位打散（一字一行）且很慢，改依版面座標重組（19-1101108：147 秒 → 0.2 秒、涵蓋率 100%）；涵蓋率 < 90% 退回 Docling |

### ppt / pptx

LibreOffice 轉 PDF（會略過隱藏投影片）→ 每張投影片走整頁 VLM（文字層 + OCR + Gemma）→ 依可見投影片順序附上**圖表數據**（`ppt_charts.py`，程式讀圖表定義，保證正確）與**備忘稿**（python-pptx）。
不用 Docling 讀 pptx：它只留下圖片佔位，圖片內容與版面都會遺失（同簡報類 PDF 的問題）。
伺服器有文泉驛正黑，中文可正常轉出，但字型與原檔（微軟正黑體）不同，版面可能略有位移。

### xls / xlsx / xlsm

`.xls` 先用 LibreOffice 轉 xlsx → Docling 每個工作表一頁（空白工作表也佔一頁）。
- **隱藏工作表 Docling 不輸出內容**（網頁上會標註）
- **圖表**（`excel_extras.py`）：openpyxl 讀圖表定義，取類型、標題、座標軸、數列名稱與數值（Excel 存檔時的快取，沒有才回查儲存格）→ Markdown 表格；
  再附「數據摘要（程式計算）」：每個數列的最高、最低、起訖與**升降區段**；最後由 Gemma（純文字，不傳圖）依數據寫一兩句說明。
  實測 Gemma 單獨判斷走勢會出錯（把有回落的數列說成「均呈上升」、把兩條曲線的區段混在一起），所以走勢一律由程式計算後讓模型引用。
  Docling 自己也會把圖表轉成表格，但沒有座標軸、資料來源與摘要，已移除改用上述版本。
  新式圖表（chartEx：瀑布圖、樹狀圖等）openpyxl 讀不到，只計數標註
- **圖片與圖形**（`excel_drawings.py`）：自己讀 drawing XML（openpyxl 會漏群組內圖片、流程圖方塊與箭頭、儲存格內圖片）。
  流程圖、截圖加編號標示等含圖形的區塊 → LibreOffice 每塊印成一張圖 → OCR + Gemma（附圖形文字），輸出流程步驟 / 編號說明；
  單獨的圖片同 docx 做法 OCR + Gemma；太大的拼貼區塊逐張描述圖片並列出圖形文字。
- **內嵌物件**（`embedded_objects.py`）：Excel 裡看起來像圖的流程圖常是嵌入的 Visio（.xls 轉檔時 LibreOffice 會丟掉）→ 從原檔取出，
  程式讀 Visio 連接線列出「A →（Y）B」流程（保證正確）＋ 印成圖給 Gemma；內嵌的 Word / Excel / PDF 遞迴解析
- Docling 會用空白把表格補成等寬，`tidy()` 會壓縮（問答集 496 列：33 萬字 → 6.6 萬字）
- 待評估：問答集這類「一列一題」的表格，切 chunk 時可能更適合轉成逐列「欄名：值」

### 其他格式（Docling 支援、音訊影片除外）

| 格式 | 處理 |
|---|---|
| .odt / .rtf | LibreOffice 轉 docx → Word 流程（含接受修訂） |
| .odp | 簡報流程 |
| .ods | Excel 流程（含圖表、圖片） |
| .html .htm .xhtml .mhtml .mht | Docling 直接讀；網頁預覽放在沙箱 iframe（不執行 script、CSP 只允許內嵌圖片，郵件追蹤像素不會連出去） |
| .txt .md .csv .adoc .tex .vtt .xml 等 | Docling 直接讀；**非 UTF-8（如 Big5）先轉 UTF-8**，否則 Docling 會讀成亂碼 |
| .epub、iWork（.pages .key .numbers）、.afp / .ebcdic | Docling 直接讀，無原始預覽 |

音訊、影片不處理（使用者決定 2026-11-05）。.xml 只支援 Docling 認得的類型（JATS、USPTO、XBRL），其他 XML 會顯示解析失敗。

### 回歸測試（`tests/`，2026-11-17）

`.venv/bin/python -m pytest`（49 項、約 20 秒）；`-m "not slow"` 只跑不需 Docling / LibreOffice 的（約 13 秒）。**修改解析程式後都要跑一次。**
- Gemma / OCR 換成假的（`conftest.fake_models`），結果固定、不佔共用服務；測試檔在專案外（data、06_KM），找不到會 skip
- 每項對應一個修過的問題：編碼與 CSV、tidy / clean、加密 / 鎖定 / 損毀、局部失敗、郵件、PDF 亂碼與還原度關卡、表單 Word、Excel 繪圖 / Visio、PPT 圖表
- 不 import `parse_server`（會接管 `/tmp/parse_server`，影響執行中的服務）；暫存檔在 `code/tmp/doc_parsing/pytest/`

### 局部失敗（2026-11-17）

一頁 / 一個附件失敗不影響其他筆；Docling 整份失敗改走 VLM、Excel 單一工作表圖表出錯只標該工作表。API 狀態與結果多了 `failed_pages`（沒有內容）與 `warning_pages`（可能不完整），有失敗頁時 `partial: true`；網頁狀態列顯示「N 頁解析失敗」。詳見技術說明 13.2b。

### 解析完整度（2026-11-18）

解析結束後，程式讀原檔文字逐頁比對解析結果（不用模型）：網頁每頁標示「✓ 完整 / ⚠ 請留意 / 模型描述」，請留意的頁列出原文有、結果找不到的行；狀態列顯示整份摘要。API 狀態多 `verify_summary`、JSON 每筆多 `verify`，MCP 的 get_outline 也有。VLM 頁只比對畫面上看得到的字（文字層 ∩ OCR）。詳見技術說明 13.2c（`verify.py`）。

### PDF 還原度防護（2026-11-12）

- **還原度關卡**：Docling 頁輸出與該頁文字層比對，涵蓋不到八成就改走 VLM（向量流程圖、組織圖、被當成圖片的表格）。例：證照說明書第 4 頁 31% → 91%
- **文字層亂碼**：PDF 字型缺 Unicode 對應時文字層是亂碼（`ҏξߎᑼ…`），直接走 VLM 且不參考文字層。例：警示帳戶聯絡窗口彙總表整份 36 頁原本輸出全是亂碼
- **VLM 輸出清理**：LaTeX 符號（`$\square$` 等）轉成 □ ✓ ~；Gemma 捏造的圖片網址（example.com）移除

### 加密檔案

PDF 開啟密碼、Office（doc/docx/xls/xlsx/ppt/pptx）與 ODF 文件密碼、加密壓縮檔一律不嘗試密碼，回「檔案已加密，無法解析」
（API `error_code: file_encrypted`；附件 / 壓縮檔內的檔案加密則只有那一筆標示）。只限制列印的 PDF、Excel 內建預設密碼的檔案照常解析。

### 壓縮檔（.zip / .7z / .rar / .tar 系列 / 單檔 .gz）

`archive_parts.py` 安全解開後，每個檔案遞迴走 `pipeline.parse`（與郵件附件共用 `parse_child`；郵件中的壓縮檔附件也會拆，巢狀最多 2 層）。
加密的不解；> 200 個檔案、解開後 > 500MB、壓縮比 > 200 倍不解；路徑清理、略過符號連結與 __MACOSX 等系統檔；
Windows 中文檔名（Big5、未標 UTF-8）以 cp950 還原。`.rar` 透過 7z，無樣本未實測。詳見 `docs/解析流程技術說明.md` 9A。

### 郵件（.eml / .msg）

`email_parts.py` 拆解：.eml 用 Python email、.msg 用 extract-msg。
- 第一列是表頭（主旨、寄件者、收件者、副本、日期、附件清單）＋ 本文（HTML 本文經 Docling 轉 Markdown）
- **每個附件依自己的格式再走一次 `pipeline.parse`**（PDF 逐頁、Word 走 Word 流程、Excel 含圖表…），結果接在後面，標題如「附件 2「xxx.pdf」・第 3 頁」
- 郵件內附的郵件也會拆（最多 2 層），檔名用它的主旨
- 本文中引用的內嵌圖片（cid）短邊 ≥ 150px → OCR + Gemma 描述，**插回本文中圖片原位置**（不另列附件；同一張圖只描述一次）；
  小圖（簽名檔 Logo）移除；本文沒引用的內嵌大圖才列為附件；外部連結圖片不下載。本文預覽會把 cid 圖片換成 data URI
- 不支援的附件（如 .zip）會列出但不解析
- .msg 本文四層備援：extract-msg 還原 HTML → **自行還原 RTF 封裝的 HTML（`rtf_html.py`，保留表格、處理 cp950 造字）** → RTF 經 LibreOffice 轉換（表格會遺失）→ 純文字。
  實測三封台灣 Outlook 郵件都是 RTF 封裝 HTML（`\fromhtml1`、cp950），extract-msg 皆 UnicodeDecodeError；改用 LibreOffice 時
  `信用卡Skills進線量暨歷程報表.msg` 8 張表格全變純文字、債券郵件的平台比較表遺失，自行還原後皆完整
- .msg 的附件尚無真實樣本測試

### PDF

分流規則（`pipeline.classify_page`）：**直式、文字層 ≥ 30 字、圖片面積 < 10% → Docling；其餘 → 整頁 VLM**。
依 `非結構1104測試.pdf` 與 `sit_arkkb` 規章實測訂定：規章頁全部落在 Docling；
測試集第 1 頁（直式流程圖，圖片 11%）Docling 漏 21/25 行，正確分到 VLM。

**複雜表格改走 VLM**（`pipeline.complex_table_pages`）：Docling 解析後，若某頁的表格含合併儲存格（row_span / col_span > 1），該頁改走整頁 VLM。
- 實測 `data/20260701【信用卡】115年機場停車.pdf` 第 2 頁：各卡別對應不同門檻與天數、合併範圍彼此交錯，Docling（TableFormer 精確模式、關閉 cell matching 皆同）
  把 15 種卡別擠成一格、底部小表格內容重複塞進三欄；VLM 逐組正確
- 沒有合併儲存格的表格 Docling 大致正確（規章 PDF 的表格都屬此類），維持走 Docling
- 試過用 PDF 的表格線判斷 Docling 是否解析錯，不可靠（Word 匯出的 PDF 每行文字都有底色矩形，誤判很多），已放棄
- VLM 在合併儲存格也可能出錯（外收件作業 p9 把隔壁欄內容抄進合併格），prompt 已要求「合併格只填實際涵蓋範圍、空白格留空」
- **跨頁表格**（表格從上一頁延續）逐頁解析時會斷開，Docling 與 VLM 都一樣，尚未處理

| 頁面類型 | 處理方式 | 實測 |
|---|---|---|
| 純文字（規章、作業手冊） | Docling 標準 pipeline | `sit_arkkb` 5 份 41 頁約 6 秒；「第一條」等標題抓得到 |
| 簡報、圖表、流程圖 | `page_vlm.py` 整頁 | `data/非結構1104測試.pdf` 29 頁：**VLM 漏 6.7%、Docling 漏 26%**（Docling 會把流程圖整塊當圖片丟掉，連上面的原生文字一起） |
| 掃描頁 | `page_vlm.py`（無文字層，只靠 OCR 校對） | 尚無樣本 |

`page_vlm.py` 每頁流程：

1. 頁面轉圖（預設 300 dpi）
2. 抽 PDF 文字層
3. Nemotron OCR 讀字
4. Gemma 看圖輸出 Markdown；字詞以 **文字層 > OCR > Gemma 自行辨識** 為準，表格結構與閱讀順序由 Gemma 判斷

## 三、模型與服務

（下表是行內環境；本機 Demo 版改用的雲端服務見〈〇、本機 Demo 版〉。）

| 用途 | 模型 / 服務 | 來源 | 位置 |
|---|---|---|---|
| 文件解析 | Docling 2.146 | IBM | `.venv`（repo 根目錄） |
| PDF 版面、表格 | docling-layout-heron、TableFormer | IBM | `.venv/docling_models/`（`--artifacts-path`，搭配 `HF_HUB_OFFLINE=1`） |
| OCR | **Azure AI Document Intelligence** prebuilt-layout（2026-11-24 起，計費 NT$324.24 / 1000 頁） | Microsoft | `http://10.13.60.113:5002`；`PARSE_OCR=nemotron` 可改回 Nemotron（25634，POC 比較用） |
| 看圖、整理結構 | Gemma 4 31B（`llm-dgx-medium-01`） | Google | `http://10.13.60.113:30380/router/v1`（OpenAI 相容） |

同主機其他 OCR：25630（nemotron 偵測 + v2_multilingual 辨識）、25631（doctr + 微調辨識）、
**25632 是 PP-OCRv5（百度），不能用**。

已排除：PP-OCR、MinerU、PaddleOCR-VL（中國模型）；Granite-Docling（IBM，但繁中召回只有 42–64%、錯字多、很慢）。

## 四、關鍵設定與實測發現

| 設定 | 說明 |
|---|---|
| `mm_processor_kwargs: {max_soft_tokens: 1120}` | Gemma 服務端預設 280，圖會被縮到約 800px；調成 1120 錯字明顯減少，速度幾乎不變。每次請求都要帶 |
| 附 PDF 文字層 | 修正「不足20萬」被讀成「不足20億」這類錯誤 |
| 附 OCR 結果 | 修正截圖內專有名詞（折溢價損益、持有券數、大溪場…） |
| 圖片內的表格 | 寫成一列一行「欄名：值」，不用 Markdown 表格（圖片可能位在表格儲存格內，巢狀表格會變成 `&#124;` 亂碼） |
| `$\rightarrow$` | 統一換成 `→`（`vlm_common.clean`） |
| VLM `max_tokens` | 整頁預設 8192；回傳 `finish_reason=length` 時自動以 16384 重試，仍截斷則在內容結尾與網頁備註標示。實測機場停車 3 月版第 2 頁：合併儲存格逐列展開（每列重複約 400 字的停放場站）後需 4,896 token，原本 4096 上限讓最後三組卡別與其後內容**靜默遺失** |
| Docling 圖片 | 加 `--image-export-mode placeholder`，否則 md 內嵌 base64 圖片，檔案可達 1.6MB |
| GPU | 一律用 1 號卡（`CUDA_VISIBLE_DEVICES=1`） |

## 五、程式

2026-11-20 依 [`docs/領域地圖.md`](docs/領域地圖.md) 拆成套件（行為不變：重構前後以假模型解析同一批檔案，結果逐字相同）。
內文提到的檔名（例如 `form_docx.py`）都在下表的資料夾裡；`pipeline.py` 保留原本所有名稱（`pipeline.parse` 等照常可用）。

| 位置 | 檔案 | 用途 |
|---|---|---|
| 根目錄 | **`pipeline.py`** | **主入口**：命令列，以及相容層（原本的 `pipeline.X` 名稱都還在） |
| `domain/` | `result.py`、`errors.py`、`formats.py` | 解析結果（`ParseResult`、`PageResult`、JSON / Markdown 輸出、失敗與警告筆）、加密 / 鎖定檔偵測與錯誤訊息、支援格式（唯一一份） |
| `parsing/`（核心域） | `dispatch.py` | `parse()`：檢查 → 依格式分派 → 停止處理 → 完整度 |
| | `pdf.py`、`image.py` | PDF 逐頁分流與改道、整頁 VLM；圖片檔 |
| | `word.py`、`revisions.py`、`form_docx.py` | Word：接受修訂、表單型版面重組 |
| | `ppt.py`、`ppt_charts.py` | 簡報、PowerPoint 圖表數據 |
| | `excel.py`、`excel_extras.py`、`excel_drawings.py`、`embedded_objects.py` | Excel：工作表、圖表、繪圖物件、內嵌物件（Visio） |
| | `mail.py`、`email_parts.py`、`rtf_html.py` | 郵件：本文、內嵌圖片、附件；.msg 本文還原 |
| | `archive.py`、`archive_parts.py`、`container.py` | 壓縮檔安全解開；容器內檔案的遞迴解析 |
| | `generic.py`、`docling.py`、`tidy.py` | 網頁 / 文字檔、Docling 包裝（含誤標頁首頁尾）、Markdown 清理 |
| `quality/` | `text.py`、`verify.py` | 文字比對共用工具（正規化、頁碼、版面文字）、解析完整度 |
| `inference/` | `vlm_common.py`、`vlm_pictures.py` | Gemma / OCR 呼叫（提示詞、截斷與迴圈處理、並行名額）、文件內嵌圖片描述 |
| `conversion/` | `soffice.py`、`render.py`、`proc_util.py` | LibreOffice 轉檔、預覽圖、外部程式逾時整組結束 |
| `service/` | `parse_server.py`、`web/`、`job_manager.py`、`job_runner.py` | **解析網頁與 API**（`./serve.sh` 啟停）、工作排程與子程序 |
| | `mcp_server.py` | MCP 服務（`./serve_mcp.sh` 啟停） |
| | `api_client.py` | API 呼叫範例（只用 requests，可單獨複製使用） |
| `tests/` | | 回歸測試（`.venv/bin/python -m pytest`） |
| `experiments/` | | 早期比較實驗與一次性腳本（服務不使用；未包含在此 repo） |

環境：在 repo 根目錄執行 `uv sync`，會建立 `.venv`（套件見 `pyproject.toml`）。另外需要：
- Docling 模型：放在 `.venv/docling_models` 就離線執行；沒有就第一次執行時從 Hugging Face 下載
- LibreOffice（Word / 簡報）、7z（部分壓縮檔）
- 模型服務（Gemma、OCR）的位址在 `inference/vlm_common.py`

此 repo 不含：虛擬環境、測試輸出（`output/`）、實驗腳本（`experiments/`）、Granite 模型、快取檔。

常用指令（在 repo 根目錄執行）：

```bash
# 自動分流（PDF / 圖片 / doc / docx）
CUDA_VISIBLE_DEVICES=1 .venv/bin/python pipeline.py 檔案 [...] -o 輸出資料夾 [--mode auto|docling|vlm]

# 解析網頁（同一支腳本，自動判斷平台）
#   DGX：http://10.13.60.113:25700（log：/tmp/parse_server/server.log，使用 GPU 1）
#   Windows 本機（Git Bash）：http://localhost:25700（只聽本機；用 .venv 的 uv 環境；log：D:/code/tmp/parse_server/server.log）
./serve.sh start | stop | restart | status

# PDF 純文字頁
HF_HUB_OFFLINE=1 CUDA_VISIBLE_DEVICES=1 .venv/bin/docling convert --from pdf --to md --no-ocr --device cuda \
  --image-export-mode placeholder --artifacts-path .venv/docling_models --output 輸出資料夾 檔案.pdf

# docx（先接受修訂）+ 內嵌圖片描述（單獨執行某個步驟時）
.venv/bin/python -m parsing.revisions 原檔.docx -o accepted/
HF_HUB_OFFLINE=1 CUDA_VISIBLE_DEVICES=1 .venv/bin/python -m inference.vlm_pictures accepted/原檔.docx -o 輸出資料夾
```

### 輸出格式

- **Markdown**：每頁以 `<!-- page N 標題 -->` 分隔
- **JSON**（`--format json|both`、網頁「下載 JSON」）：每頁 / 工作表 / 郵件本文 / 附件頁一筆，與網頁上的列一一對應

```json
{"file": "x.msg", "file_type": ".msg", "parsed_at": "2026-11-05T17:30:18+08:00", "mode": "auto", "kind": "paged",
 "page_count": 37,
 "pages": [{"index": 16,
            "source": ["附件二.msg", "簡便行文.msg", "簡便行文.pdf"],   // 來源檔路徑，空陣列＝上傳的檔案本身
            "source_page": 1,                                       // 在來源檔裡的頁碼（PDF 頁、投影片頁、工作表順序；Word/網頁為 null）
            "title": "…・第 1 頁", "route": "docling", "reason": "直式文字頁（圖片 1%）",
            "status": "done", "note": "",
            "meta": {},                                             // 郵件：email 表頭與附件清單；Excel：sheet/rows/cols/hidden；
                                                                    // 簡報：slide_no；Word：revisions_accepted；文字檔：encoding
            "content": "## 標題\n\n內文…"}]}
```

網頁上方「顯示」選單可切換右側為 排版後 / Markdown / JSON；JSON 檢視顯示該列對應的那一筆（content 為網頁顯示用的截斷版，下載的不截斷）。

不採用 Docling 原生 JSON（DoclingDocument）：它只涵蓋 Docling 解析的部分，VLM 頁、郵件附件、Excel 圖表摘要都不在裡面，且元素層級很細、檔案很大。

### 解析服務（API）

- `/api/v1/*`：parse_upload（multipart，建議）/ parse（base64）→ status → result（md 或 json）→ delete；風格參考 Melody（POST＋JSON），但以 job_id 查詢。詳見 `docs/API說明.md`
- 不存資料庫（工作資料夾暫存，取完刪除或 24 小時清除）、不驗證身分（pid 只是標示）
- 每份工作獨立子程序（`job_manager.py`、`job_runner.py`）：同時 5 份（每份約 2.7GB 記憶體、2.1GB GPU 記憶體）、全域 Gemma / OCR 並行上限 6、取消或逾時後寬限 120 秒再強制中止
- multipart 上傳分段寫入硬碟（上傳 81MB 時伺服器記憶體 69MB → 71MB）
- 設定以環境變數調整（`PARSE_MAX_JOBS` 等），見技術說明 14.0、15

### MCP 服務（給行內其他 AI 代理）

- `mcp_server.py`：MCP Streamable HTTP，`http://10.13.60.113:25701/mcp`；`./serve_mcp.sh start|stop|restart|status`（解析 API 須同時執行）
- 只是轉接層，呼叫上面的解析 API，排隊 / 上限 / 逾時 / 取消共用
- 工具：parse_document（file_url 或 file_base64；短時間內完成直接回結果目錄）→ get_status → get_outline → get_result（分頁、分段，一次最多 10 萬字）→ delete_job
- file_url 不允許連到本機 / 保留位址；Host 標頭白名單（DNS rebinding 保護）；無驗證（同 API）
- 給其他團隊的說明：`docs/MCP說明.md`

### 取消與逾時

- 網頁「停止」按鈕 / `POST /api/v1/cancel`：排隊中直接取消；處理中等目前步驟結束後停止，超過寬限強制中止；已完成的頁面保留、可下載，其餘標「未處理」
- 每份工作 60 分鐘上限（從開始處理起算；2026-11-11 由 30 分鐘調整）；命令列 `--timeout 分鐘`（預設不限）
- LibreOffice / 7z 逾時整個程序群組一起結束（`proc_util.run_killable`；原本會殘留 soffice.bin）
- 單張圖片描述失敗只影響那張（原本 Word / 網頁會整份失敗）

### 網頁版設計注意

- 輪詢 `/api/jobs/{id}` 只回狀態與每頁摘要（含版本號 `rev`），每頁內容走 `/api/jobs/{id}/pages/{idx}`，版本變了才抓；
  伺服器依版本快取轉好的 HTML。前端上一次回應回來才排下一次輪詢
- 原因：`債券相關資訊取得方式 公告格式更新.msg`（Excel 附件多個 2,000+ 列工作表）原本每次輪詢回傳 7.7MB、伺服器要 5 秒，
  請求堆積又跟解析搶 CPU，看起來像卡住（解析 135 秒 → 修正後 39 秒、輪詢 ≤ 15KB）
- 網頁上每張表格只顯示前 300 列、每頁最多 40 萬字（會提示），**下載的 Markdown 不截斷**
- 郵件附件的列只會新增、不重建已畫好的列
- **原始頁面放大**（2026-11-18）：左側面板內縮放（－ / ＋ / 符合寬度、Ctrl＋滾輪、拖曳），點圖開全螢幕檢視（滾輪縮放、拖曳、←/→ 換頁）；放大時載入 220 DPI 高解析度圖（`/api/jobs/{id}/hires/…`，由預覽資料夾的 `source.pdf` 即時產生）。Excel / 文字預覽改放大字體。詳見技術說明 14.5

## 六、切 chunk 的觀察

- Docling **HybridChunker**：依 token 上限合併 / 拆分，會從句子中間切斷，表格被攤平成「`欄, 值 = 值`」
- Docling **HierarchicalChunker**：每個段落 / 表格一塊，過度碎片化（39 塊、中位數 29 tokens），Q 與 A 被拆開
- 現行 parent chunk（ARKKB）：固定長度 + overlap，表格與句子被切斷、重複內容多、標題只有檔名、`&lt;` 未還原
- 根本問題：**docx 的「一、」「Q1：」只是粗體段落，不是 Word 標題樣式**，所以抓不到標題；PDF 則抓得到，但沒有層級
- 方向：轉 md → 補標題層級 → 依標題切、表格不切斷（太長則依列拆並重複表頭）、每塊帶章節路徑

## 七、待辦

| 項目 | 說明 |
|---|---|
| 全量測試 | 用 `06_KM` 實際文件（約 600 PDF、135 Excel、40 Word）跑一次，統計失敗、截斷、各路線比例與耗時（建議下班時間，注意共用服務負擔） |
| 後處理 | 標題層級重建（節 > 目 > 條 > 一、 > （一））、刪目錄、清 `(back)` 與多餘粗體、刪除線處理（`&gt;` 還原已完成） |
| 跨頁表格 | 逐頁解析時從表格中間斷開（Docling 與 VLM 皆然） |
| 切 chunk | 依標題切、表格不切斷、帶章節路徑；可用 `eval/` 的 416 題評測比較答對率 |
| prompt 調整 | 圖表要寫出圖例與資料來源；系統截圖的代碼精簡 |
| 未測樣本 | 掃描型 PDF、`.rar`、帶附件的 `.msg`、RTF 本文含內嵌圖片的 `.msg`、iWork、`.afp` / `.ebcdic` |
| 服務 | 目前單機、無身分驗證；正式上線（系統批次送檔）時再評估多機佇列、驗證、監控 |
| 待確認 | 法遵對「中國模型微調的衍生模型」是否禁止 |

## 測試輸出（`output/`，未包含在此 repo）

| 資料夾 | 內容 |
|---|---|
| `granite_docling/` | Granite-Docling 結果（已放棄） |
| `doc_test/`、`revision_test/` | 新版 Docling 讀 .doc、追蹤修訂測試 |
| `chunks/` | 切 chunk 示範 |
| `vlm_pictures/`、`vlm_pictures_ocr/` | 停車場 docx 圖片描述（只 Gemma / Gemma + OCR） |
| `pdf_test/` | 規章類 PDF（Docling） |
| `slides_test/` | 晨會簡報：Docling / 圖片 VLM / 整頁 VLM（280、1120、+OCR） |
| `ocr25634/` | Nemotron OCR 原始回應 |
| `test1104/` | 非結構測試集：Docling vs 整頁 VLM |
