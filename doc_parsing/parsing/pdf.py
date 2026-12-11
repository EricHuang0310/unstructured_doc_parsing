"""PDF：逐頁分流（Docling / VLM）、改道（複雜表格、還原度關卡、Docling 失敗）、整頁 VLM"""
import io
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from inference import vlm_common as vc
from conversion.render import PREVIEW_DPI, keep_preview_source
from domain.result import PageResult, ParseResult, mark_stopped
from parsing.docling import complex_table_pages, docling_convert, misplaced_furniture, table_continuations
from parsing.tidy import continue_table, tidy
from quality.text import MISSING_GLYPH_MIN, garbled_text_layer, missing_glyphs, norm, page_text_lines, text_coverage


VLM_DPI = 300       # 送 VLM / OCR 的頁面解析度
MAX_IMAGE_RATIO = 0.10
MIN_TEXT_CHARS = 30
DOCLING_MIN_COVERAGE = 0.8   # Docling 頁的輸出至少要涵蓋該頁文字層八成的字，否則改走 VLM
DOCLING_MIN_CHARS = 10       # 文字層（扣掉版面文字、頁碼）少於這個字數不檢查；2026-11-20 由 50 降為 10（見 quality/text.py 檔頭）


def classify_page(page) -> tuple[str, str]:
    """回傳 (route, 理由)"""
    w, h = page.get_width(), page.get_height()
    raw = page.get_textpage().get_text_range()
    text = len(raw.strip())
    img = 0.0
    for o in page.get_objects(max_depth=3):
        if o.type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
            left, bottom, right, top = o.get_bounds()
            img += max(0, min(right, w) - max(left, 0)) * max(0, min(top, h) - max(bottom, 0))
    ratio = min(1.0, img / (w * h))
    if text < MIN_TEXT_CHARS:
        return "vlm", "幾乎沒有文字層（掃描或純圖片）"
    if garbled_text_layer(raw):  # Docling 會照抄亂碼，還原度關卡也比不出來（拿亂碼比亂碼），一開始就改走 VLM
        return "vlm", "文字層是亂碼（PDF 字型缺 Unicode 對應），改走 VLM"
    if missing_glyphs(raw) >= MISSING_GLYPH_MIN:  # Docling 只讀文字層，缺的字會整個不見（還原度關卡也比不出來）
        return "vlm", "文字層有缺字（字型缺 Unicode 對應，英文、數字等讀成空白），改走 VLM"
    if w > h:
        return "vlm", "橫式頁面（簡報類）"
    if ratio >= MAX_IMAGE_RATIO:
        return "vlm", f"圖片佔頁面 {ratio:.0%}"
    return "docling", f"直式文字頁（圖片 {ratio:.0%}）"



def vlm_note(info: dict) -> str:
    if info.get("truncated"):
        return "⚠ VLM 輸出過長被截斷，內容可能遺漏"
    if info.get("retried"):
        return f"內容較長，已放寬輸出上限重試（{info.get('tokens', 0)} token）"
    return ""



def parse_pdf(path: Path, res: ParseResult, preview_dir: Path | None, mode: str, workers: int, notify,
              forced: tuple[str, str] | None = None, titles: dict[int, str] | None = None,
              extra: dict[int, str] | None = None) -> None:
    """forced=(route, 理由) 強制所有頁走同一路線；titles / extra 依頁碼加上標題、在解析結果後附加內容（如備忘稿）"""
    titles, extra = titles or {}, extra or {}
    pdf = pdfium.PdfDocument(str(path))
    if preview_dir:
        keep_preview_source(path, preview_dir)
    jobs = []  # (PageResult, png, 文字層)
    for i in range(len(pdf)):
        page = pdf[i]
        route, reason = classify_page(page)
        if forced:
            route, reason = forced
        elif mode in ("docling", "vlm") and mode != route:
            route, reason = mode, f"手動指定（自動判斷：{reason}）"
        pr = PageResult(page=i + 1, route=route, reason=reason, title=titles.get(i + 1, ""), source_page=i + 1)
        res.pages.append(pr)
        if preview_dir:
            page.render(scale=PREVIEW_DPI / 72).to_pil().convert("RGB").save(preview_dir / f"page_{i + 1}.png")
            res.preview_pages = i + 1
        if route == "vlm":  # pdfium 非 thread-safe：主執行緒先 render
            buf = io.BytesIO()
            page.render(scale=VLM_DPI / 72).to_pil().convert("RGB").save(buf, format="PNG")
            jobs.append((pr, buf.getvalue(), page.get_textpage().get_text_range().strip()))
    notify()

    docling_pages = [p for p in res.pages if p.route == "docling"]
    if docling_pages and res.ctl.stopped():
        for p in docling_pages:
            mark_stopped(p, res.ctl.reason)
        docling_pages = []
    def to_vlm(p: PageResult, reason: str) -> None:
        """Docling 頁改走整頁 VLM（主執行緒 render：pdfium 非 thread-safe）"""
        p.route, p.status, p.reason = "vlm", "pending", reason
        page = pdf[p.page - 1]
        buf = io.BytesIO()
        page.render(scale=VLM_DPI / 72).to_pil().convert("RGB").save(buf, format="PNG")
        jobs.append((p, buf.getvalue(), page.get_textpage().get_text_range().strip()))

    conts: dict[int, dict] = {}   # 跨頁表格：頁碼 → 上一頁最後一張表格的表頭與最後一列（table_continuations）
    if docling_pages:
        for p in docling_pages:
            p.status = "running"
        notify()
        t0 = time.perf_counter()
        try:
            doc = docling_convert(path)
        except Exception as e:  # noqa: BLE001
            # Docling 整份處理（記憶體不足、檔案結構異常等）：不讓整份失敗，原本要走 Docling 的頁全部改走 VLM
            doc = None
            for p in docling_pages:
                to_vlm(p, f"Docling 解析失敗（{type(e).__name__}: {str(e)[:80]}），改走 VLM")
        if doc is not None:
            sec = (time.perf_counter() - t0) / len(docling_pages)
            complex_pages = {} if mode == "docling" else complex_table_pages(doc)
            try:
                conts.update(table_continuations(doc))
            except Exception:  # noqa: BLE001
                pass
            text_lines = page_text_lines(pdf) if mode != "docling" else []
            try:
                rescued = misplaced_furniture(doc, [pdf[i].get_textpage().get_text_range() for i in range(len(pdf))])
            except Exception:  # noqa: BLE001
                rescued = {}
            for p in docling_pages:
                if p.page in complex_pages:
                    # Docling 對合併儲存格的表格常解析錯（如卡別與權益對不上），改走整頁 VLM
                    to_vlm(p, f"直式文字頁，但有 {complex_pages[p.page]} 張含合併儲存格的表格，改走 VLM")
                    continue
                try:
                    md = tidy(doc.export_to_markdown(page_no=p.page, image_placeholder=""))
                except Exception as e:  # noqa: BLE001
                    to_vlm(p, f"Docling 匯出這一頁失敗（{type(e).__name__}），改走 VLM")
                    continue
                c = conts.get(p.page)
                if c and c["first_table"]:   # 這頁開頭的表格接續上一頁：補上表頭、續列標示（kerfu Richart 卡權益第 3 頁）
                    md = continue_table(md, c["header"], c["label"])
                head, foot = rescued.get(p.page, ([], []))
                head = [t for t in head if norm(t) not in norm(md)]
                foot = [t for t in foot if norm(t) not in norm(md)]
                if head or foot:
                    md = "\n\n".join(x for x in ["\n\n".join(head), md, "\n\n".join(foot)] if x)
                cov, n = text_coverage(text_lines[p.page - 1], md) if text_lines else (1.0, 0)
                if n >= DOCLING_MIN_CHARS and cov < DOCLING_MIN_COVERAGE:
                    # Docling 會把向量繪製的流程圖、圖表整塊丟掉，連上面的文字一起（說明書第 4 頁只還原 31%），改走整頁 VLM
                    to_vlm(p, f"直式文字頁，但 Docling 只還原文字層 {cov:.0%} 的文字（多半是向量繪製的流程圖或圖表），改走 VLM")
                    continue
                p.markdown = md + extra.get(p.page, "")
                p.status, p.seconds = "done", sec
                p.note = "圖片未描述（文字頁）"
        notify()

    def run(job):
        pr, png, text = job
        if res.ctl.stopped():
            mark_stopped(pr, res.ctl.reason)
            notify()
            return
        pr.status = "running"
        notify()
        t0 = time.perf_counter()
        try:
            ocr_text = vc.ocr(png, f"{path.stem}_p{pr.page}.png")
            pr._ocr = ocr_text or ""   # 完整度檢查用（畫面上看得到的字）；不是 dataclass 欄位，不會寫進結果
            if not ocr_text:
                pr.note = "OCR 失敗，只用 Gemma"
            if garbled_text_layer(text):  # 亂碼文字層當「保證正確」的校對參考會誤導 Gemma，不傳
                text = ""
                pr.note = "、".join(x for x in [pr.note, "文字層是亂碼（PDF 字型缺 Unicode 對應），未參考文字層"] if x)
            elif missing_glyphs(text) >= MISSING_GLYPH_MIN:
                text = vc.MISSING_GLYPH_NOTE + text
            prompt = vc.PAGE_PROMPT
            c = conts.get(pr.page)
            if c:   # 上一頁以表格結尾：告訴 Gemma 表頭與最後一列，延續的表格才能用同樣的欄位輸出
                prompt += vc.TABLE_CONT_HINT.format(header=" | ".join(c["header"]), label=c["label"] or "（空白）")
            info = {}
            pr.markdown = tidy(vc.vlm(png, prompt, text, ocr_text, info=info)) + extra.get(pr.page, "")
            pr.note = "、".join(x for x in [pr.note, vlm_note(info)] if x)
            pr.status = "done"
        except Exception as e:  # noqa: BLE001
            pr.status, pr.note = "error", f"{type(e).__name__}: {e}"
        pr.seconds = time.perf_counter() - t0
        notify()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(run, jobs))
