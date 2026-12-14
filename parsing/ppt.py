"""簡報：轉 PDF → 每張投影片整頁 VLM；圖表數據、備忘稿附在該頁後面"""
from pathlib import Path

import pypdfium2 as pdfium

from conversion.soffice import soffice_convert
from domain.result import ParseResult
from parsing.pdf import parse_pdf


def parse_ppt(path: Path, res: ParseResult, preview_dir: Path | None, workers: int, notify, work: Path) -> None:
    """簡報：LibreOffice 轉 PDF（會略過隱藏投影片）→ 每張投影片整頁 VLM；
    圖表數據（程式從 pptx 讀出，ppt_charts.py）與備忘稿附在該頁後面"""
    res.message = "轉成 PDF"
    notify()
    pdf = soffice_convert(path, "pdf", work)
    res.verify_source = ("pdf", pdf)   # 投影片的原文：轉出 PDF 的文字層（只含可見投影片、畫面內的文字）
    titles, extra, warn, slide_no, n_charts = {}, {}, "", {}, {}
    try:
        from pptx import Presentation

        from parsing.ppt_charts import slide_charts
        pptx = path if path.suffix.lower() == ".pptx" else soffice_convert(path, "pptx", work)
        slides = [(i + 1, s) for i, s in enumerate(Presentation(str(pptx)).slides) if s._element.get("show") != "0"]
        n_pages = len(pdfium.PdfDocument(str(pdf)))
        if len(slides) == n_pages:
            for page, (no, s) in enumerate(slides, 1):
                titles[page] = f"投影片 {no}"
                slide_no[page] = no
                charts, n_charts[page] = slide_charts(s)
                notes = s.notes_slide.notes_text_frame.text.strip() if s.has_notes_slide else ""
                add = ("\n\n" + charts if charts else "") + ("\n\n### 備忘稿\n\n" + notes if notes else "")
                if add:
                    extra[page] = add
        else:
            warn = f"投影片數（{len(slides)}）與轉出頁數（{n_pages}）不符，未附圖表數據與備忘稿"
    except Exception as e:  # noqa: BLE001
        warn = f"讀取備忘稿失敗：{type(e).__name__}"
    res.message = warn
    parse_pdf(pdf, res, preview_dir, "vlm", workers, notify, forced=("vlm", "簡報投影片"), titles=titles, extra=extra)
    for p in res.pages:
        if p.page in slide_no:
            p.meta["slide_no"] = slide_no[p.page]
        if p.page in extra and p.status == "done":
            add = ([f"圖表 {n_charts[p.page]} 個（數據由程式讀出）"] if n_charts.get(p.page) else []) \
                + (["含備忘稿"] if "### 備忘稿" in extra[p.page] else [])
            p.note = "、".join(x for x in [p.note] + add if x)
    notify()
