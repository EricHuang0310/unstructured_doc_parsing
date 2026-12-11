"""
VLM（Gemma）+ OCR 共用工具

分工：OCR 負責「字」（專有名詞、數字準），VLM 負責「結構與理解」（表格、流程、截圖說明）。
呼叫 VLM 時把 PDF 文字層與 OCR 結果一併附上，讓 VLM 以它們為準校正錯字。

- Gemma：內部 vLLM（llm-dgx-medium-01，OpenAI 相容），每張圖帶 max_soft_tokens=1120
  （服務端預設 280 會把圖縮到約 800px，小字容易讀錯）
  有環境變數 GEMINI_API_KEY（demo 機，可寫在 doc_parsing/.env）→ 改用 Google AI Studio 的 OpenAI 相容端點：
    模型 PARSE_VLM_MODEL（預設 gemma-4-31b-it，與內部同為 Gemma 4 31B）；503 過載重試仍失敗就改用
    PARSE_VLM_FALLBACK（預設 gemma-4-26b-a4b-it）10 分鐘。AI Studio 不接受 mm_processor_kwargs（400）；
    Gemma 4 預設會先思考（每次多約 500 token、10 秒以上）：送 reasoning_effort="minimal" 關掉（實測思考 0 token；
    "none"/"low" 與 thinking_budget 都回 400）。PARSE_VLM_THINKING=default 可恢復思考，此時 max_tokens 另加思考額度；
    輸出若仍有 <thought>…</thought> 一律刪掉
- OCR：環境變數 PARSE_OCR 選擇（預設 azure）
    azure     Azure AI Document Intelligence prebuilt-layout 容器（10.13.60.113:5002，計費 NT$324.24 / 1000 頁）：
              全文＋勾選框（□ / ☑）＋表格結構（轉成 Markdown 附在後面）。2026-11-24 比較：截圖表格正確率 91% → 98%
    nemotron  內部 Nemotron 文字＋表格服務（10.13.60.113:25634），POC 比較用；正式環境不會有
    nvidia    NVIDIA 雲端 Nemotron OCR v2（build.nvidia.com，需環境變數 NVIDIA_API_KEY）：demo 機沒有內網服務時用。
              比照內部 25634（OCR-service-code/services/ocr_merged）：文字 OCR（內部是 docTR，這裡用 Nemotron OCR v2）
              ＋ Nemotron 3.5 Parse 表格（double 模式＋guarded，後處理用同一份 parse_tables.py），表格 Markdown 插在
              原本文字行的位置。PARSE_NVIDIA_TABLES=0 只做文字。沒做頁面轉正、沒有勾選框；圖片會傳到 NVIDIA。
              設了 NVIDIA_API_KEY 且沒設 PARSE_OCR 時預設用這個
  OCR 失敗一律回空字串，VLM 照常進行（只用 Gemma 看圖）
"""
import base64
import contextlib
import os
import re
import threading
import time

import requests


def _load_dotenv(path=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")) -> None:
    """讀 doc_parsing/.env（KEY=VALUE，等號兩側可有空白、值可加引號）；已存在的環境變數優先"""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip().removeprefix("export ").strip()
            v = v.strip().strip('"').strip("'")
            if k:
                os.environ.setdefault(k, v)


_load_dotenv()

GEMINI_KEY = os.environ.get("GEMINI_API_KEY")
AI_STUDIO = bool(GEMINI_KEY)
if AI_STUDIO:
    VLM_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    VLM_MODEL = os.environ.get("PARSE_VLM_MODEL", "gemma-4-31b-it")
    VLM_FALLBACK = os.environ.get("PARSE_VLM_FALLBACK", "gemma-4-26b-a4b-it")
else:
    VLM_URL = "http://10.13.60.113:30380/router/v1/chat/completions"
    VLM_MODEL = "llm-dgx-medium-01"
    VLM_FALLBACK = ""
VLM_THINKING = os.environ.get("PARSE_VLM_THINKING", "minimal")   # minimal＝關掉思考；default＝模型預設（會思考）
THINK_TOKENS = 0 if VLM_THINKING == "minimal" else 4096   # 有思考時思考也算在 max_tokens 內（實測約 500 token）
FALLBACK_SECONDS = 600
_fallback_until = 0.0
OCR_URL = "http://10.13.60.113:25634/ocr"
AZURE_URL = "http://10.13.60.113:5002/formrecognizer/documentModels/prebuilt-layout:syncAnalyze?api-version=2023-07-31"
NVIDIA_OCR_URL = "https://ai.api.nvidia.com/v1/cv/nvidia/nemotron-ocr-v2"
NVIDIA_PARSE_URL = "https://ai.api.nvidia.com/v1/retrieval/nvidia/nemotron-3.5-parse/parse"
NVIDIA_PARSE_MAX = (1664, 2048)   # 官方建議的最大輸入解析度（寬, 高）
NVIDIA_TABLES = os.environ.get("PARSE_NVIDIA_TABLES", "1") != "0"
NVIDIA_INLINE_MAX = 180_000   # 內嵌 base64 上限（字元數，官方範例）；超過就切條（_strips）
OCR_BACKEND = (os.environ.get("PARSE_OCR") or ("nvidia" if os.environ.get("NVIDIA_API_KEY") else "azure")).lower()
PROXIES = {"http": None, "https": None}  # 內部服務不走代理
SOFT_TOKENS = 1120

# 全域並行閘門：多份工作（多個子程序）同時跑時，限制同時打到共用 Gemma / OCR 服務的請求數。
# 由 job_manager 建立 job_runner.FileSlots（flock，強制中止也不會漏名額）傳給子程序，set_gate() 設定；沒設時不限制。
_gate = None


def set_gate(gate) -> None:
    global _gate
    _gate = gate


def _slot():
    if _gate is None:
        return contextlib.nullcontext()
    return _gate.slot() if hasattr(_gate, "slot") else _gate

PAGE_PROMPT = """這是銀行內部文件（可能是簡報或掃描頁）的一頁。請把整頁內容轉成 Markdown（繁體中文）：
- 頁面標題用 ##，區塊小標用 ###
- 表格一律輸出成 Markdown 表格，保留列名與欄名，合併儲存格的值填入每一格；一頁有多張表要分開輸出；數字逐字照抄（含正負號），不可推算或補值
- 合併儲存格只能填入它在畫面上實際涵蓋的列與欄，不要把隔壁欄的內容抄過來；原本就空白的儲存格留空
- 條列、說明框、箭頭流程依閱讀順序輸出（流程用「A → B」）
- 截圖或照片：抄寫看得清楚的文字，並用一句話說明它在表達什麼
- 忽略每頁重複的頁首頁尾（公司標語、部門名稱、「內部教育訓練資料」等聲明、頁碼）
- 看不清楚的字標示（無法辨識），不要猜
- 有刪除線的文字照抄，並在後面標示「（刪除線）」（修訂對照表常用刪除線表示已取消的項目）
- 填寫欄、簽名欄的底線一律只寫「＿＿＿」（三個），不要重複輸出底線或空白格線（曾因此陷入重複輸出到被截斷）
只輸出 Markdown，不要加說明。"""

PICTURE_PROMPT = """這是銀行內部知識文件中的一張圖片（可能是系統或 App 操作截圖、表單、表格、流程圖、公告或現場照片）。
請用繁體中文輸出：
【圖中文字】抄寫畫面上看得清楚的文字，依版面由上到下、由左到右；看不清楚的不要猜，標示「（無法辨識）」。Logo 圖示只列出確定的名稱，不要推測。
圖中若有表格，不要用 Markdown 表格（圖片可能位在表格儲存格內），改成一列一行「欄名：值；欄名：值」；系統畫面中的大量代碼、流水號只需抄寫重點欄位。
【圖片說明】一到兩句話說明這張圖在表達什麼（例如哪個系統的哪個操作步驟、流程的先後順序、表格的重點）。
填寫欄、簽名欄的底線一律只寫「＿＿＿」（三個），不要重複輸出底線。
若圖片只是裝飾（分隔線、圖示、Logo），只輸出「【圖片說明】裝飾圖片」。"""

DRAWING_PROMPT = """這是 Excel 工作表中一組繪圖物件轉成的圖片（可能是流程圖、圖形加說明框，或系統截圖加上編號 / 說明標示）。
請用繁體中文輸出：
【圖中文字】依版面由上到下、由左到右抄寫看得清楚的文字；看不清楚的不要猜。截圖中的大量代碼、流水號只需抄寫重點欄位。
【流程】只有流程圖才寫：依箭頭方向一行一步，格式「步驟 → 下一步」；判斷（菱形）節點的每個分支都要寫出條件，例如「5.1 為保戶 →（Yes）6. 查詢繳納保費」。沒有箭頭就不要寫這段。
【標示說明】只有截圖加上編號或說明框才寫：依編號順序一行一個，寫出每個編號或說明框指向畫面上的哪個欄位、按鈕或區域，以及要做的操作。
【圖片說明】一到兩句話說明這張圖在表達什麼。
填寫欄、簽名欄的底線一律只寫「＿＿＿」（三個），不要重複輸出底線。"""

SHAPE_HINT = """

【圖形文字】程式從 Excel 圖形（方塊、說明框）直接讀出，字詞保證正確，但順序可能是亂的，且不含截圖內的文字。圖形上的字詞一律以此為準。
{text}"""

EDGE_HINT = """

【連接關係】程式從 Visio 連接線讀出，保證正確（可能缺少少數沒黏好的線）。【流程】請以此為主，畫面上看得到但這裡沒有的箭頭再補上。
{text}"""

TEXT_LAYER_HINT = """

【PDF 文字層】程式從 PDF 抽出，字詞與數字保證正確，但順序可能是亂的，且不含圖片中的文字。
凡是文字層有的字詞與數字，一律以文字層為準。
{text}"""

MISSING_GLYPH_NOTE = "（注意：這份文字層有缺字——部分英文、數字、名稱讀成空白，所以會出現「、 、 、」這類空位；缺的部分請依畫面與 OCR 補上）\n"

TABLE_CONT_HINT = """

【上一頁的表格】上一頁最後是一張表格，欄位為：{header}；最後一列第一欄是「{label}」。
如果這一頁開頭是同一張表格的延續（第一欄空白、或內容接續上一頁），請用相同的欄位輸出成 Markdown 表格，
延續那一列的第一欄填「{label}（續）」；若這一頁開頭不是表格的延續，就忽略這段說明。"""

OCR_HINT = """

【OCR 結果】含圖片內文字；字詞與數字大多正確，但順序可能是亂的、表格常被拆成一格一行，也可能夾雜少量雜訊字元（如浮水印）。
若最後附有「OCR 偵測到的表格」，可參考其列與欄的對應；仍以畫面為準判斷結構。字詞與數字的寫法以 OCR 結果為準（文字層優先於 OCR），明顯是雜訊的字元則忽略。
{text}"""


_usage = {"azure_pages": 0, "azure_failed": 0}
_usage_lock = threading.Lock()


def usage() -> dict:
    """這個程序送出的 Azure OCR 頁數（計費對帳用；每份工作一個子程序）"""
    with _usage_lock:
        return dict(_usage)


def ocr(png: bytes, filename: str = "page.png", timeout: int = 300) -> str:
    """整頁 / 圖片 OCR，回傳依版面順序的文字（失敗回空字串，讓 VLM 照常進行）"""
    try:
        with _slot():
            if OCR_BACKEND == "nvidia":
                return _nvidia(png, timeout)
            if OCR_BACKEND != "azure":
                return _nemotron(png, filename, timeout)
            try:
                return _azure(png, timeout)
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
                # 偶發失敗（2026-11-26 Richart 卡權益第 4 頁：單獨重送 9 秒就成功）→ 等 3 秒重試一次；4xx 格式錯誤不重試
                if isinstance(e, requests.HTTPError) and e.response is not None and e.response.status_code not in (408, 429) \
                        and e.response.status_code < 500:
                    raise
                print(f"  [warn] Azure OCR 失敗，3 秒後重試：{type(e).__name__}: {e}", flush=True)
                time.sleep(3)
                return _azure(png, timeout)
    except Exception as e:  # noqa: BLE001
        if OCR_BACKEND == "azure":
            with _usage_lock:
                _usage["azure_failed"] += 1
        print(f"  [warn] OCR（{OCR_BACKEND}）失敗，只用 VLM：{type(e).__name__}: {e}", flush=True)
        return ""


def _nemotron(png: bytes, filename: str, timeout: int) -> str:
    r = requests.post(OCR_URL, files={"file": (filename, png, "image/png")}, data={"mode": "page"},
                      proxies=PROXIES, timeout=timeout)
    r.raise_for_status()
    return "\n".join(p.get("combined_text", "") for p in r.json().get("pages", [])).strip()


def _nvidia_headers() -> dict:
    key = os.environ.get("NVIDIA_API_KEY")
    if not key:
        raise RuntimeError("PARSE_OCR=nvidia 需要環境變數 NVIDIA_API_KEY")
    return {"Authorization": f"Bearer {key}", "Accept": "application/json"}


def _encode_fit(im) -> bytes | None:
    """PNG 放得下就用 PNG，否則 JPEG（品質 90 → 75）；都超過內嵌上限回 None"""
    import io
    limit = NVIDIA_INLINE_MAX * 3 // 4 - 64
    for fmt, kw in (("PNG", {"optimize": True}), ("JPEG", {"quality": 90}), ("JPEG", {"quality": 75})):
        buf = io.BytesIO()
        im.save(buf, fmt, **kw)
        if buf.tell() <= limit:
            return buf.getvalue()
    return None


def _strips(png: bytes) -> list[tuple[bytes, int, int]]:
    """大圖切成數條橫向長條（原解析度，盡量切在空白列，不切到字），每條都在內嵌上限內；回 [(圖檔, 上緣 y, 高度)]。
    NVCF assets 上傳 2026-12 已回 410 Gone；整張縮小會讓小字讀錯（實測「A-07」→「--7」），所以改切條"""
    import io
    from PIL import Image
    im = Image.open(io.BytesIO(png)).convert("L")
    w, h = im.size
    # 每列的深色像素比例：二值化後縮成寬 1（BOX 平均），0 表示整列空白
    dark = list(im.point(lambda p: 255 if p < 160 else 0).resize((1, h), Image.BOX).getdata())
    out, top, step = [], 0, h
    while top < h:
        bottom = min(h, top + step)
        if bottom < h:   # 往上找最近的空白列（最多退到這條的一半）
            for y in range(bottom, top + max(1, (bottom - top) // 2), -1):
                if dark[y] == 0:
                    bottom = y
                    break
        if not any(dark[top:bottom]):   # 整條空白：不送
            top = bottom
            continue
        data = _encode_fit(im.crop((0, top, w, bottom)))
        if data is None and bottom - top > 64:
            step = max(64, (bottom - top) // 2)
            continue
        if data is None:   # 極端情況（64 列仍放不下）：縮小這一條（座標是比例，不受影響）
            data = _encode_fit(im.crop((0, top, w, bottom)).resize((w // 2, max(1, (bottom - top) // 2))))
        if data:
            out.append((data, top, bottom - top))
        top = bottom
    return out


def _nvidia_post(payload: dict, headers: dict, timeout: int) -> requests.Response:
    """429 / 5xx 依 Retry-After（最多 30 秒）重試，最多 3 次"""
    for i in range(4):
        r = requests.post(NVIDIA_OCR_URL, headers=headers, json=payload, timeout=timeout)
        if r.status_code not in (429, 500, 502, 503, 504) or i == 3:
            break
        wait = min(30.0, float(r.headers.get("Retry-After") or 3 * (i + 1)))
        print(f"  [warn] NVIDIA OCR {r.status_code}，{wait:.0f} 秒後重試", flush=True)
        time.sleep(wait)
    if r.status_code >= 400:
        raise requests.HTTPError(f"{r.status_code} {r.text[:300]}", response=r)
    return r


def _nvidia_boxes(png: bytes, timeout: int) -> list[dict]:
    """Nemotron OCR v2（sentence 層級＝一行一框；paragraph 會把整段併成一行）→ [{"text", "bbox": 整頁像素 xyxy}]。
    圖太大就切條，每條一個請求；座標換回整頁"""
    import io
    from PIL import Image
    w, h = Image.open(io.BytesIO(png)).size
    headers = {**_nvidia_headers(), "Content-Type": "application/json"}
    b64 = base64.b64encode(png).decode()
    if len(b64) < NVIDIA_INLINE_MAX:
        parts = [("data:image/png;base64," + b64, 0, h)]
    else:
        parts = [(("data:image/png;base64," if p[:4] == b"\x89PNG" else "data:image/jpeg;base64,")
                  + base64.b64encode(p).decode(), top, hh) for p, top, hh in _strips(png)]
    boxes = []
    for url, top, hh in parts:
        r = _nvidia_post({"input": [{"type": "image_url", "url": url}], "merge_levels": ["sentence"]}, headers, timeout)
        for d in r.json().get("data", []):
            for t in d.get("text_detections", []):
                text = ((t.get("text_prediction") or {}).get("text") or "").strip()
                pts = (t.get("bounding_box") or {}).get("points") or []
                if not text or not pts:
                    continue
                xs, ys = [p["x"] for p in pts], [p["y"] for p in pts]
                sx, sy = (w, hh) if max(xs + ys) <= 1.5 else (1, 1)   # 官方說是 0–1 比例；萬一是像素就照用
                boxes.append({"text": text, "bbox": [min(xs) * sx, top + min(ys) * sy, max(xs) * sx, top + max(ys) * sy]})
    return boxes


def _rows(boxes: list[dict]) -> list[list[dict]]:
    """文字框排成閱讀順序：上緣差距小於框高一半視為同一行，行內由左到右"""
    rows: list[list[dict]] = []
    for b in sorted(boxes, key=lambda b: (b["bbox"][1], b["bbox"][0])):
        first = rows[-1][0]["bbox"] if rows else None
        if first and b["bbox"][1] - first[1] < (first[3] - first[1]) / 2:
            rows[-1].append(b)
        else:
            rows.append([b])
    return [sorted(r, key=lambda b: b["bbox"][0]) for r in rows]


# ── Nemotron 3.5 Parse 表格：比照內部 25633（OCR-service-code/services/parse35/table_server.py）──
# double 模式（整頁一次，再把每張表裁出來重讀）＋ guarded 合併 ＋ parse_tables.postprocess（只切合併表，同服務預設 pp=split）
_PARSE_BLOCK_RE = re.compile(r"<x_([\d.]+)><y_([\d.]+)>(.*?)<x_([\d.]+)><y_([\d.]+)><class_([^>]+)>", re.S)


def _parse_call(im, timeout: int) -> str:
    """送一張圖給雲端 Parse，回傳 content（含座標、類別標記與 LaTeX 表格）；圖縮到官方建議的 1664×2048 以內"""
    import io
    from PIL import Image
    scale = min(1.0, NVIDIA_PARSE_MAX[0] / im.width, NVIDIA_PARSE_MAX[1] / im.height)
    if scale < 1.0:
        im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    for i in range(4):
        r = requests.post(NVIDIA_PARSE_URL, headers=_nvidia_headers(), timeout=timeout,
                          files={"document": ("page.png", buf.getvalue(), "image/png")})
        if r.status_code not in (429, 500, 502, 503, 504) or i == 3:
            break
        time.sleep(min(30.0, float(r.headers.get("Retry-After") or 3 * (i + 1))))
    if r.status_code >= 400:
        raise requests.HTTPError(f"{r.status_code} {r.text[:300]}", response=r)
    return r.json().get("content") or ""


def _parse_table_blocks(content: str) -> list[tuple[list[float], str]]:
    """content 裡的表格區塊 → [(比例座標 [x0, y0, x1, y1], HTML)]；LaTeX tabular 用 parse_tables 轉 HTML"""
    from inference.parse_tables import latex_tables
    out = []
    for m in _PARSE_BLOCK_RE.finditer(content):
        if m.group(6) != "Table":
            continue
        body = m.group(3)
        htmls = [body] if "<table" in body else latex_tables(body)
        if htmls:
            out.append(([float(m.group(i)) for i in (1, 2, 4, 5)], htmls[0]))
    return out


def _guarded(full: str, crop: str) -> str:
    """同內部 merge_policy="guarded"：欄數不變、文字夠像（≥ 0.8）才用裁切重讀版，否則留整頁版"""
    from difflib import SequenceMatcher
    from inference.parse_tables import parse_table
    if not crop:
        return full
    fc, _, fn = parse_table(full)
    cc, _, cn = parse_table(crop)
    key = lambda cells: re.sub(r"\s+", "", "".join(x.text for x in cells))  # noqa: E731
    if fn == cn and SequenceMatcher(None, key(fc), key(cc)).ratio() >= 0.8:
        return crop
    return full


def html_table_md(html: str) -> str:
    """HTML 表格 → Markdown；跨列 / 跨欄的值填入涵蓋的每一格（同 azure_table_md）"""
    from inference.parse_tables import parse_table
    cells, nr, nc = parse_table(html)
    if nr < 1 or nc < 1:
        return ""
    grid = [[""] * nc for _ in range(nr)]
    for x in cells:
        v = clean(x.text).replace("|", "\\|")
        for r in range(x.r, min(nr, x.r + x.rs)):
            for c in range(x.c, min(nc, x.c + x.cs)):
                grid[r][c] = v
    lines = ["| " + " | ".join(grid[0]) + " |", "|" + "---|" * nc]
    lines += ["| " + " | ".join(r) + " |" for r in grid[1:]]
    return "\n".join(lines)


def _parse_tables(png: bytes, timeout: int) -> list[dict]:
    """整頁表格：[{"bbox": 整頁像素 xyxy, "html", "markdown"}]，沒有可用內容的表不列入"""
    import io
    from PIL import Image
    from inference.parse_tables import postprocess
    im = Image.open(io.BytesIO(png)).convert("RGB")
    w, h = im.size
    htmls, bboxes = [], []
    for (x0, y0, x1, y1), html in _parse_table_blocks(_parse_call(im, timeout)):
        box = [x0 * w, y0 * h, x1 * w, y1 * h]
        pad = 0.01 * max(w, h)
        crop_box = (max(0, int(box[0] - pad)), max(0, int(box[1] - pad)), min(w, int(box[2] + pad)), min(h, int(box[3] + pad)))
        try:   # double：裁出來重讀，取裡面最大的表
            crop = _parse_table_blocks(_parse_call(im.crop(crop_box), timeout)) if crop_box[2] > crop_box[0] + 8 \
                and crop_box[3] > crop_box[1] + 8 else []
            crop_html = max((c for _, c in crop), key=len, default="")
        except Exception as e:  # noqa: BLE001  重讀失敗就用整頁版
            print(f"  [warn] Parse 表格重讀失敗，用整頁版：{type(e).__name__}: {e}", flush=True)
            crop_html = ""
        htmls.append(_guarded(html, crop_html))
        bboxes.append(box)
    out = []
    for x in postprocess(htmls, latex=False, split=True):
        md = html_table_md(x["html"])
        if md and x["src"] is not None:
            out.append({"bbox": bboxes[x["src"]], "html": x["html"], "markdown": md})
    return out


def _assign_table(bbox: list[float], tables: list[dict]) -> int | None:
    """同內部 25634 assign_table：文字框面積 ≥ 50% 落在表格框內才歸該表；多表取重疊最大者"""
    area = max(bbox[2] - bbox[0], 0) * max(bbox[3] - bbox[1], 0)
    if area <= 0:
        return None
    best, best_ov = None, 0.0
    for i, t in enumerate(tables):
        b = t["bbox"]
        ov = max(min(bbox[2], b[2]) - max(bbox[0], b[0]), 0) * max(min(bbox[3], b[3]) - max(bbox[1], b[1]), 0)
        if ov / area >= 0.5 and ov > best_ov:
            best, best_ov = i, ov
    return best


def _nvidia(png: bytes, timeout: int) -> str:
    """NVIDIA 雲端版的內部 25634（文字 OCR ＋ Nemotron 3.5 Parse 表格）：
    文字與表格同時送；落在表格裡的文字行拿掉，表格 Markdown 放在它第一行的位置，沒有任何行落入的表接在最後。
    表格失敗不影響文字（同 25634 的 table_service_failed）"""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as ex:
        f_ocr = ex.submit(_nvidia_boxes, png, timeout)
        f_tab = ex.submit(_parse_tables, png, timeout) if NVIDIA_TABLES else None
        boxes = f_ocr.result()
        try:
            tables = f_tab.result() if f_tab else []
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] Nemotron Parse 表格失敗，只用文字：{type(e).__name__}: {e}", flush=True)
            tables = []
    for b in boxes:
        b["table"] = _assign_table(b["bbox"], tables) if tables else None
    out, placed = [], set()
    for row in _rows(boxes):
        texts = []
        for b in row:
            if b["table"] is None:
                texts.append(b["text"])
            elif b["table"] not in placed:
                if texts:
                    out.append("  ".join(texts))
                    texts = []
                out.append(tables[b["table"]]["markdown"])
                placed.add(b["table"])
        if texts:
            out.append("  ".join(texts))
    out += [t["markdown"] for i, t in enumerate(tables) if i not in placed]
    return "\n".join(out).strip()


def _azure(png: bytes, timeout: int) -> str:
    """Azure Layout：全文（閱讀順序）＋表格結構。全文裡的表格是一格一行，對應關係會亂，所以另外附上表格 Markdown"""
    with _usage_lock:
        _usage["azure_pages"] += 1
    r = requests.post(AZURE_URL, data=png, headers={"Content-Type": "image/png"}, proxies=PROXIES, timeout=timeout)
    r.raise_for_status()
    a = r.json()["analyzeResult"]
    text = _marks(a.get("content", ""))
    tables = [azure_table_md(t) for t in a.get("tables", []) if t.get("rowCount", 0) >= 2 and t.get("columnCount", 0) >= 2]
    if tables:
        text += "\n\n【OCR 偵測到的表格（列與欄的對應）】\n\n" + "\n\n".join(tables)
    return text.strip()


def _marks(s: str) -> str:
    """勾選框標記 → 符號"""
    return s.replace(":unselected:", "□").replace(":selected:", "☑")


def azure_table_md(t: dict) -> str:
    """Azure 表格（儲存格含 rowIndex / columnIndex / rowSpan / columnSpan）→ Markdown；合併儲存格的值填入涵蓋的每一格"""
    rows, cols = t["rowCount"], t["columnCount"]
    grid = [[""] * cols for _ in range(rows)]
    for c in t.get("cells", []):
        v = _marks(c.get("content", "")).replace("\n", " ").replace("|", "\\|").strip()
        for r in range(c["rowIndex"], min(rows, c["rowIndex"] + c.get("rowSpan", 1))):
            for k in range(c["columnIndex"], min(cols, c["columnIndex"] + c.get("columnSpan", 1))):
                grid[r][k] = v
    lines = ["| " + " | ".join(grid[0]) + " |", "|" + "---|" * cols]
    lines += ["| " + " | ".join(r) + " |" for r in grid[1:]]
    return "\n".join(lines)


MAX_TOKENS_RETRY = 16384
TRUNCATED_MARK = "\n\n（⚠ 模型輸出過長被截斷，以下內容可能遺漏，請對照原始文件）"


LOOP_HINT = """
注意：前一次輸出在「{unit}」上陷入無限重複。空白欄位、底線、無法辨識的內容只需寫一次，不要重複列出；完整輸出整頁內容後就結束。"""
_LOOP_RE = re.compile(r"(.{1,60}?)\1{14,}", re.S)


def repeat_tail(text: str) -> re.Match | None:
    """輸出結尾陷入重複迴圈：結尾 4000 字內，同一段（1–60 字）連續重複 15 次以上、一路重複到結尾（容許最後一段被截一半）。
    2026-11-18 作服 530 份中 5 次截斷全是這種：「\\_」「啟核：（空白）」「(無法辨識)」"""
    tail = text.rstrip()[-4000:]
    for m in _LOOP_RE.finditer(tail):
        if m.end() >= len(tail) - len(m.group(1)):
            return m
    return None


def _cut_loop(text: str) -> str:
    """把結尾的重複段縮成 3 次並註明"""
    tail_start = len(text.rstrip()) - len(text.rstrip()[-4000:])
    m = repeat_tail(text)
    if not m:
        return text
    return text[:tail_start + m.start()] + m.group(1) * 3 + "…（重複輸出已省略）"


def vlm(png: bytes, prompt: str, text_layer: str = "", ocr_text: str = "", max_tokens: int = 8192,
        timeout: int = 600, info: dict | None = None) -> str:
    """呼叫 Gemma 看圖；有文字層 / OCR 結果就附上當校對參考。
    輸出因長度上限被截斷（finish_reason=length）時，自動以 MAX_TOKENS_RETRY 重試一次；仍截斷則在結尾加註記。
    實測：機場停車 3 月版第 2 頁，合併儲存格逐列展開後超過 4096 token，表格最後三組卡別與下方小表格整段遺失。
    info：傳入 dict 會填 {"truncated": bool, "retried": bool, "tokens": int}"""
    if text_layer:
        prompt += TEXT_LAYER_HINT.format(text=text_layer)
    if ocr_text:
        prompt += OCR_HINT.format(text=ocr_text)
    retried = False
    loop_retried = False
    while True:
        with _slot():
            d = _chat([{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
                {"type": "text", "text": prompt},
            ]}], max_tokens, timeout)
        choice = d["choices"][0]
        truncated = choice.get("finish_reason") == "length"
        loop = repeat_tail(choice["message"]["content"] or "") if truncated else None
        if loop and not loop_retried:
            # 陷入重複：加大上限只會重複得更久（原本一頁 600 秒），改成指出重複的內容再試一次
            prompt += LOOP_HINT.format(unit=loop.group(1).strip()[:30])
            loop_retried = True
            continue
        if truncated and not loop and not retried and max_tokens < MAX_TOKENS_RETRY:
            max_tokens, retried = MAX_TOKENS_RETRY, True
            continue
        break
    if info is not None:
        info.update(truncated=truncated, retried=retried or loop_retried, loop=bool(loop),
                    tokens=(d.get("usage") or {}).get("completion_tokens", 0))
    raw = choice["message"]["content"] or ""
    out = clean(_cut_loop(raw) if loop else raw)
    return out + TRUNCATED_MARK if truncated else out


LATEX_SYMBOLS = {
    "square": "□", "Box": "□", "blacksquare": "■", "checkmark": "✓", "surd": "✓", "times": "×", "div": "÷",
    "sim": "~", "approx": "≈", "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥", "neq": "≠", "ne": "≠", "pm": "±",
    "rightarrow": "→", "longrightarrow": "→", "to": "→", "Rightarrow": "⇒", "leftarrow": "←", "uparrow": "↑",
    "downarrow": "↓", "bullet": "•", "cdot": "·", "circ": "°", "star": "★", "triangle": "△", "%": "%",
    "bigcirc": "○", "Delta": "Δ", "infty": "∞",
}
# 只處理「$…$」裡含反斜線指令的段落（$\square$、$\square 1$、$2026/05/12 \sim 2026/05/13$）；
# NT$1,350 之類的貨幣符號：兩個 $ 之間沒有反斜線指令，不會動
_LATEX_SPAN = re.compile(r"\$([^$\n]{0,200}?\\{1,2}(?:[A-Za-z]+|%)[^$\n]{0,200}?)\$")
_LATEX_CMD = re.compile(r"\\{1,2}([A-Za-z]+|%)\s?")


def _latex_span(m) -> str:
    body = _LATEX_CMD.sub(lambda c: LATEX_SYMBOLS.get(c.group(1), c.group(0)), m.group(1))
    return m.group(0) if "\\" in body else body.strip()  # 有不認得的指令：整段照原樣
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")


def clean(md: str) -> str:
    """統一 VLM 輸出：
    - LaTeX 符號（$\\square$、$\\checkmark$、$\\sim$、箭頭…）→ □ ✓ ~ →；不認得的照原樣
    - Markdown 圖片 ![說明](網址)：網址是模型捏造的（example.com、replicate.delivery…），只留說明「（圖：…）」
      （2026-11-12 還原度檢查：合規電台第 11 頁；歷次測試輸出共出現 20 多次）
    - 去掉包住整段的 ```markdown 圍欄
    - 連續 8 個以上的底線（含跳脫的 \\_）→「＿＿＿」：簽名欄底線（2026-11-18 合規電台 115.3.11 第 27 頁陷入重複輸出 3 萬字）"""
    md = _LATEX_SPAN.sub(_latex_span, md)
    md = _IMAGE_RE.sub(lambda m: f"（圖：{m.group(1).strip()}）" if m.group(1).strip() else "", md)
    md = re.sub(r"^```(?:markdown|md)?\s*\n(.*?)\n```\s*$", r"\1", md.strip(), flags=re.S)
    md = re.sub(r"(?:\\?[_＿]){8,}\\?", "＿＿＿", md)
    return md.strip()


CHART_SUMMARY_PROMPT = """以下是 Excel 圖表的定義與數據（Markdown），最後一行「數據摘要」是程式算好的最高、最低、起訖值，保證正確。
請用一到兩句繁體中文說明這張圖表呈現的重點（整體走勢、數列之間的比較）。規則：
- 只能根據提供的數據，不要推測原因或補充數據以外的資訊；數字照抄，不要四捨五入
- 走勢一律依「數據摘要」中每個數列的「每一點都上升／下降」或「上升／下降區段」描述，不要自行判斷；不同數列的區段不同時要分開說
- 圓餅圖的數值是原始數值，不是百分比，除非數據本身就是百分比
只輸出說明文字。

"""


_THOUGHT_RE = re.compile(r"<thought>.*?(?:</thought>|$)", re.S)


def _chat(messages: list, max_tokens: int, timeout: int) -> dict:
    """送一次 chat completions，回傳 JSON（content 已去掉思考段落）。
    內部 vLLM：帶 max_soft_tokens，不重試（照舊）。
    AI Studio：429 / 5xx 退避重試；主模型重試後仍 503 → 改用備援模型 FALLBACK_SECONDS 秒"""
    global _fallback_until
    if not AI_STUDIO:
        r = requests.post(VLM_URL, proxies=PROXIES, timeout=timeout, json={
            "model": VLM_MODEL, "temperature": 0, "max_tokens": max_tokens,
            "mm_processor_kwargs": {"max_soft_tokens": SOFT_TOKENS}, "messages": messages})
        r.raise_for_status()
        return r.json()
    headers = {"Authorization": f"Bearer {GEMINI_KEY}"}
    model = VLM_FALLBACK if VLM_FALLBACK and time.time() < _fallback_until else VLM_MODEL
    for attempt in range(6):
        try:
            body = {"model": model, "temperature": 0, "max_tokens": max_tokens + THINK_TOKENS, "messages": messages}
            if VLM_THINKING != "default":
                body["reasoning_effort"] = VLM_THINKING
            r = requests.post(VLM_URL, headers=headers, timeout=timeout, json=body)
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == 5:
                raise
            print(f"  [warn] Gemma（{model}）連線失敗，重試：{type(e).__name__}", flush=True)
            time.sleep(5)
            continue
        if r.ok:
            d = r.json()
            for c in d.get("choices", []):
                msg = c.get("message") or {}
                msg["content"] = _THOUGHT_RE.sub("", msg.get("content") or "").lstrip()
            return d
        if r.status_code not in (429, 500, 502, 503, 504) or attempt == 5:
            raise requests.HTTPError(f"{r.status_code} {r.text[:300]}", response=r)
        if r.status_code == 503 and model != VLM_FALLBACK and VLM_FALLBACK and attempt >= 1:
            print(f"  [warn] {model} 過載（503），改用 {VLM_FALLBACK} {FALLBACK_SECONDS // 60} 分鐘", flush=True)
            model, _fallback_until = VLM_FALLBACK, time.time() + FALLBACK_SECONDS
            continue
        wait = min(60.0, float(r.headers.get("Retry-After") or 5 * 2 ** attempt))
        print(f"  [warn] Gemma（{model}）{r.status_code}，{wait:.0f} 秒後重試", flush=True)
        time.sleep(wait)
    raise RuntimeError("unreachable")


def llm(prompt: str, max_tokens: int = 512, timeout: int = 120) -> str:
    """純文字呼叫 Gemma（不傳圖片）"""
    with _slot():
        d = _chat([{"role": "user", "content": prompt}], max_tokens, timeout)
    return clean(d["choices"][0]["message"]["content"])
