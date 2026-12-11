"""網頁預覽：PDF 頁面圖、保留 source.pdf（放大檢視時產生高解析度圖）"""
import os
import shutil
from pathlib import Path

import pypdfium2 as pdfium



PREVIEW_DPI = 110   # 網頁左側預覽圖
PREVIEW_MAX_PAGES = 50  # 預覽最多頁數


def keep_preview_source(pdf_path: Path, outdir: Path) -> None:
    """網頁放大檢視用：把產生預覽的 PDF 留在預覽資料夾（source.pdf），放大時依需要即時產生高解析度頁面圖。
    Word / 簡報轉出的 PDF 在暫存資料夾，解析完就刪掉，所以要另外留一份；失敗只是不能高解析度放大"""
    dst = outdir / "source.pdf"
    if dst.exists():
        return
    try:
        try:
            os.link(pdf_path, dst)
        except OSError:
            shutil.copy2(pdf_path, dst)
    except OSError:
        pass


def render_previews(pdf_path: Path, outdir: Path, dpi: int = PREVIEW_DPI, max_pages: int = PREVIEW_MAX_PAGES) -> int:
    keep_preview_source(pdf_path, outdir)
    pdf = pdfium.PdfDocument(str(pdf_path))
    for i in range(min(len(pdf), max_pages)):
        pdf[i].render(scale=dpi / 72).to_pil().convert("RGB").save(outdir / f"page_{i + 1}.png")
    return min(len(pdf), max_pages)
