"""網頁、文字檔等：Docling 直接讀；編碼偵測、CSV 檢查、失敗退回原文"""
import html
import re
import time
from pathlib import Path

from domain.formats import FORMAT_GROUPS, HTML_SUFFIXES, TEXT_SUFFIXES
from domain.result import PageResult, ParseResult, mark_stopped
from parsing.docling import docling_any
from parsing.tidy import tidy


SOURCE_PREVIEW_CHARS = 300_000

ENCODINGS = ("utf-8-sig", "cp950", "big5hkscs", "gb18030", "latin-1")  # 台灣舊文字檔常見 Big5（cp950）


def _unicode_encoding(data: bytes) -> str:
    """BOM → utf-8-sig / utf-16 / utf-32；沒有 BOM 時，ASCII 字元在 UTF-16 會留下規律的 0x00（偶數或奇數位置）"""
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"),
                     (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            return enc
    sample = data[:4096]
    if len(sample) >= 16:
        even, odd = sample[0::2], sample[1::2]
        even_nul, odd_nul = even.count(0) / len(even), odd.count(0) / len(odd)
        if odd_nul > 0.3 and even_nul < 0.05:
            return "utf-16-le"
        if even_nul > 0.3 and odd_nul < 0.05:
            return "utf-16-be"
    return ""


def decode_text(data: bytes) -> tuple[str, str]:
    """回傳 (文字, 編碼)。cp950 使用含造字區對應的解碼（造字 → Unicode 私用區，與 Windows 一致）；
    否則造字會解碼失敗而改試 big5hkscs，香港增補字在造字區放的是別的字，會解成錯字"""
    from parsing.rtf_html import decode_cp950
    enc = _unicode_encoding(data)
    if enc:  # 有 BOM 或明顯是 UTF-16：不能落到 latin-1（2026-11-11 格式測試：UTF-16 BE / LE 檔整份亂碼）
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:  # 預覽時截斷在字的中間
            return data.decode(enc, "replace"), enc
    for enc in ENCODINGS:
        try:
            return (decode_cp950(data, "strict") if enc == "cp950" else data.decode(enc)), enc
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace"), "utf-8"


def _read_text(path: Path, limit: int = SOURCE_PREVIEW_CHARS) -> str:
    return decode_text(path.read_bytes()[: limit * 4])[0][:limit]


def to_utf8(path: Path, work: Path) -> tuple[Path, str]:
    """文字類 / 網頁檔不是 UTF-8 時另存 UTF-8 副本（Docling 會把 Big5 當 latin-1 讀成亂碼）"""
    suf = path.suffix.lower()
    if suf not in TEXT_SUFFIXES and suf not in (".html", ".htm", ".xhtml"):
        return path, ""
    text, enc = decode_text(path.read_bytes())
    if enc in ("utf-8-sig",):
        return path, ""
    if suf in (".html", ".htm", ".xhtml"):
        text = re.sub(r'(<meta[^>]+charset=["\']?)[\w-]+', r"\1utf-8", text, flags=re.I)
    out = work / path.name
    out.write_text(text, encoding="utf-8")
    return out, enc


def html_frame(html_text: str) -> str:
    """把 HTML 放進沙箱 iframe 預覽：不執行 script、不載入外部資源（避免郵件追蹤像素）"""
    csp = ('<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
           'img-src data:; style-src \'unsafe-inline\'; font-src data:">')
    return f'<iframe class="htmlframe" sandbox="" srcdoc="{html.escape(csp + html_text, quote=True)}"></iframe>'


def source_preview(path: Path) -> str:
    suf = path.suffix.lower()
    if suf in (".html", ".htm", ".xhtml"):
        return html_frame(_read_text(path))
    if suf in (".mhtml", ".mht"):
        from parsing.email_parts import mhtml_html
        return html_frame(mhtml_html(path))
    if suf in TEXT_SUFFIXES:
        return f'<pre class="srcpre">{html.escape(_read_text(path))}</pre>'
    return '<div class="placeholder">此格式不提供原始預覽</div>'


CSV_MIN_CONSISTENCY = 0.98  # 欄位數一致的列少於這個比例（Excel 匯出的 CSV 為 100%；IT13…csv 91% 時 Docling 仍失敗） → 不是規格正確的 CSV，改輸出原始文字


def csv_check(text: str) -> tuple[str, str, str]:
    """CSV 體檢，回傳 (處理方式, 給 Docling 的內容或原文, 說明)；處理方式：table / text
    - 表頭前有說明行（例如資料庫工具輸出的「-----」「Time: 0.4 ms」）→ 說明行另列，其餘照常轉表格
    - 欄位數不一致的列太多（psql 匯出：空行、內容換行未加引號、文字裡的逗號）→ 原文輸出
      Docling 對這種檔案不報錯、直接輸出空白（2026-11-11 格式測試：81MB 的 IT13…csv 輸出 0 字）"""
    import csv
    import io as _io
    from collections import Counter
    csv.field_size_limit(1 << 30)
    sample = text[:200_000]
    try:
        delim = csv.Sniffer().sniff(sample[:20_000], delimiters=",;\t|").delimiter
    except csv.Error:
        delim = ","
    counts = []
    for row in csv.reader(_io.StringIO(text), delimiter=delim):
        if any(c.strip() for c in row):
            counts.append(len(row))
    if not counts:
        return "text", text, ""
    width = Counter(counts).most_common(1)[0][0]
    lines = text.splitlines(keepends=True)
    head = 0
    for i, line in enumerate(lines[:50]):  # 第一個符合主要欄位數的非空行 = 表頭
        row = next(csv.reader([line], delimiter=delim), [])
        if len(row) == width:
            head = i
            break
    # 一致率只算表頭之後（表頭前的說明行不算）：小檔案 2 行說明 + 31 列資料原本只有 94%，被誤判成不規則（回歸測試抓到）
    body = "".join(lines[head:]) if head else text
    rest = [len(r) for r in csv.reader(_io.StringIO(body), delimiter=delim) if any(c.strip() for c in r)]
    ratio = sum(1 for c in rest if c == width) / len(rest) if rest else 0
    if width < 2 or ratio < CSV_MIN_CONSISTENCY:
        return "text", text, (f"CSV 欄位數不一致（{len(rest):,} 列中只有 {ratio:.0%} 是 {width} 欄），"
                              f"不是規格正確的 CSV，以原始文字輸出")
    if head and any(l.strip() for l in lines[:head]):
        return "table", body, f"表頭前 {head} 行說明文字另列在表格前"
    return "table", text, ""


def parse_generic(path: Path, res: ParseResult, preview_dir: Path | None, workers: int, notify, work: Path) -> None:
    from inference.vlm_pictures import describe_pictures

    res.kind = "flow"
    suf = path.suffix.lower()
    kind = next((label for label, sufs in FORMAT_GROUPS if suf in sufs), "其他")
    pr = PageResult(page=1, route="docling", reason=f"{kind}（{suf}）：Docling 直接讀取", status="running",
                    preview_html=source_preview(path))
    res.pages.append(pr)
    res.message = "Docling 解析"
    notify()
    t0 = time.perf_counter()
    if res.ctl.stopped():
        mark_stopped(pr, res.ctl.reason)
        return
    src, enc = to_utf8(path, work)
    extra_notes, preface = [], ""
    if suf == ".csv":
        text = src.read_text(encoding="utf-8-sig", errors="replace")
        how, body, why = csv_check(text)
        if why:
            extra_notes.append(why)
        if how == "text":
            pr.markdown, pr.route = text.strip(), "text"
            pr.status, pr.seconds = "done", time.perf_counter() - t0
            pr.note = "、".join(x for x in [f"原始編碼 {enc}，已轉 UTF-8" if enc else ""] + extra_notes if x)
            pr.meta = {"encoding": enc or "utf-8", "csv_fallback": "text"}
            res.message = ""
            notify()
            return
        if body is not text:
            preface = text[: len(text) - len(body)].strip()
            src = work / f"body_{path.name}"
            src.write_text(body, encoding="utf-8")
    try:
        doc = docling_any(src)
    except Exception as e:  # noqa: BLE001
        raw = src.read_text(encoding="utf-8", errors="replace").strip() if suf in TEXT_SUFFIXES else ""
        if raw:  # 文字類：解析失敗就輸出原文，內容不遺失
            pr.markdown, pr.route, pr.status = raw, "text", "done"
            pr.note = "、".join(x for x in [f"原始編碼 {enc}，已轉 UTF-8" if enc else ""] + extra_notes
                               + [f"Docling 無法解析（{type(e).__name__}），以原始文字輸出"] if x)
        else:
            pr.status, pr.note = "error", f"Docling 無法解析此檔案（{type(e).__name__}: {str(e)[:200]}）"
        pr.seconds = time.perf_counter() - t0
        res.message = ""
        notify()
        return

    def progress(done, total):
        res.message = f"圖片描述 {done}/{total}"
        notify()

    n, n_fail, n_skip = describe_pictures(doc, path.stem, workers=workers, on_done=progress, stopped=res.ctl.stopped)
    pr.markdown = tidy(doc.export_to_markdown(image_placeholder="", include_annotations=True))
    if preface:
        pr.markdown = preface + "\n\n" + pr.markdown
    if not pr.markdown.strip() and suf in TEXT_SUFFIXES:  # 防線：Docling 沒報錯但輸出空白，原檔卻有內容
        raw = src.read_text(encoding="utf-8", errors="replace").strip()
        if raw:
            pr.markdown, pr.route = raw, "text"
            extra_notes.append("Docling 輸出為空，改以原始文字輸出")
    pr.status, pr.seconds = "done", time.perf_counter() - t0
    pr.note = "、".join(x for x in [f"原始編碼 {enc}，已轉 UTF-8" if enc else ""] + extra_notes + [f"圖片描述 {n} 張" if n else "",
                                    f"圖片描述失敗 {n_fail} 張" if n_fail else "",
                                    f"圖片未描述 {n_skip} 張（{res.ctl.reason}）" if n_skip else ""] if x)
    pr.meta = {"encoding": enc or "utf-8", "pictures_described": n} if suf in TEXT_SUFFIXES | HTML_SUFFIXES else {"pictures_described": n}
    res.message = ""
    notify()
