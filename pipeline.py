"""
文件解析主流程：依格式與頁面類型自動分流

  PDF ── 逐頁判斷 ─┬─ 直式、有文字、圖片面積 < 10% ──▶ Docling（版面 + TableFormer，不做 OCR）
                   └─ 其他（橫式簡報、圖表、流程圖、掃描頁）──▶ 整頁：PDF 文字層 + Nemotron OCR + Gemma
  圖片 ──▶ 整頁：OCR + Gemma
  doc / docx ──▶（.doc 先轉 docx）接受追蹤修訂 ──▶ Docling 讀 XML ──▶ 內嵌圖片：OCR + Gemma
  odt / rtf 同 Word（LibreOffice 先轉 docx）；odp 同簡報；ods 同 Excel
  eml / msg ──▶ 表頭 + 本文（HTML 經 Docling）＋ 每個附件遞迴走本流程（郵件內的郵件也拆，最多 2 層）
  zip / 7z / rar / tar(.gz/.bz2/.xz) / 單檔 gz ──▶ 安全檢查後解開 ＋ 每個檔案遞迴走本流程（加密的不解）
  html / mhtml / md / txt / csv / adoc / tex / vtt / xml / epub / iWork / afp / ebcdic ──▶ Docling 直接讀 ＋ 圖片 OCR + Gemma
  ppt / pptx ──▶ LibreOffice 轉 PDF ──▶ 每張投影片整頁 VLM（文字層 + OCR + Gemma）＋ 備忘稿
  xls / xlsx ──▶（.xls 先轉 xlsx）Docling 逐工作表轉 Markdown 表格 ＋ 圖表（讀定義取數據＋摘要）＋ 圖片（OCR + Gemma）

分流門檻依 data/非結構1104測試.pdf 與 sit_arkkb 規章 PDF 實測訂定（見 README）。

命令列：HF_HUB_OFFLINE=1 CUDA_VISIBLE_DEVICES=1 .venv/bin/python pipeline.py <檔案> [...] -o 輸出資料夾 [--mode auto|docling|vlm] [--format md|json|both]
網頁版：python -m service.parse_server

2026-11-20 依 docs/領域地圖.md 拆成套件（domain / parsing / quality / inference / conversion / service）；
本檔只留命令列與相容層：原本的 pipeline.X 名稱都還在，新程式請直接 import 各模組
"""
import argparse
import json
import time
from pathlib import Path

from domain.formats import (  # noqa: F401
    ARCHIVE_SUFFIXES,
    CONTAINER_SUFFIXES,
    EMAIL_SUFFIXES,
    EXCEL_SUFFIXES,
    FORMAT_GROUPS,
    GENERIC_SUFFIXES,
    HTML_SUFFIXES,
    IMAGE_SUFFIXES,
    OTHER_DOCLING_SUFFIXES,
    PDF_SUFFIXES,
    PPT_SUFFIXES,
    SUPPORTED,
    TEXT_SUFFIXES,
    WORD_SUFFIXES,
)
from domain.result import (  # noqa: F401
    Control,
    PageResult,
    ParseResult,
    _WARNING_RE,
    mark_stopped,
    page_issues,
    page_record,
    verify_summary,
)
from domain.errors import (  # noqa: F401
    ENCRYPTED_MSG,
    EncryptedFileError,
    LOCK_FILE_MSG,
    ODF_SUFFIXES,
    OFFICE_DEFAULT_PASSWORD,
    OFFICE_SUFFIXES,
    _office_default_key,
    encryption_kind,
    friendly_error,
    is_lock_file,
)
from conversion.soffice import (  # noqa: F401
    SOFFICE,
    SOFFICE_TIMEOUT,
    soffice_convert,
)
from conversion.render import (  # noqa: F401
    PREVIEW_DPI,
    PREVIEW_MAX_PAGES,
    keep_preview_source,
    render_previews,
)
from parsing.docling import (  # noqa: F401
    ARTIFACTS,
    _any_converter,
    _converter,
    _docling_lock,
    _generic_lock,
    complex_table_pages,
    converter,
    docling_any,
    docling_convert,
    misplaced_furniture,
)
from parsing.tidy import (  # noqa: F401
    _TABLE_SEP,
    _split_row,
    clean_table,
    compact_table_line,
    tidy,
)
from quality.text import (  # noqa: F401
    PAGE_NO,
    PAGE_NO_RE,
    _cov_norm,
    garbled_text_layer,
    norm,
    page_text_lines,
    text_coverage,
)
from parsing.pdf import (  # noqa: F401
    DOCLING_MIN_COVERAGE,
    MAX_IMAGE_RATIO,
    MIN_TEXT_CHARS,
    VLM_DPI,
    classify_page,
    parse_pdf,
    vlm_note,
)
from parsing.image import (  # noqa: F401
    parse_image,
)
from parsing.word import (  # noqa: F401
    FORM_MIN_COVERAGE,
    PREVIEW_TIMEOUT,
    _describe_form_pictures,
    parse_word,
)
from parsing.ppt import (  # noqa: F401
    parse_ppt,
)
from parsing.excel import (  # noqa: F401
    SHEET_PREVIEW_COLS,
    SHEET_PREVIEW_ROWS,
    parse_excel,
    sheet_html,
)
from parsing.generic import (  # noqa: F401
    CSV_MIN_CONSISTENCY,
    ENCODINGS,
    SOURCE_PREVIEW_CHARS,
    _read_text,
    _unicode_encoding,
    csv_check,
    decode_text,
    html_frame,
    parse_generic,
    source_preview,
    to_utf8,
)
from parsing.mail import (  # noqa: F401
    OUTLOOK_INTERNAL_FILES,
    _CID_IMG,
    _mail_header_html,
    _mail_header_md,
    body_inline_images,
    describe_inline,
    fill_inline_images,
    mark_inline_images,
    parse_email,
)
from parsing.container import (  # noqa: F401
    MAX_NESTED_DEPTH,
    parse_child,
)
from parsing.archive import (  # noqa: F401
    _archive_listing,
    parse_archive,
)
from parsing.dispatch import (  # noqa: F401
    parse,
)
from parsing.revisions import accept_file, has_revisions  # noqa: F401


def main() -> None:
    ap = argparse.ArgumentParser(description="文件解析（自動分流）")
    ap.add_argument("inputs", nargs="+")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--mode", choices=["auto", "docling", "vlm"], default="auto", help="PDF 頁面分流方式")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--format", choices=["md", "json", "both"], default="md", help="輸出格式")
    ap.add_argument("--timeout", type=float, default=0, help="每份檔案的總時間上限（分鐘），0 為不限")
    args = ap.parse_args()
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    for f in map(Path, args.inputs):
        t0 = time.perf_counter()
        try:
            res = parse(f, mode=args.mode, workers=args.workers, ctl=Control(args.timeout * 60 if args.timeout else None))
        except EncryptedFileError as e:
            print(f"✗ {f.name}  {e}（{e.detail}）", flush=True)
            continue
        if args.format in ("md", "both"):
            (out / f"{f.stem}.md").write_text(res.markdown() + "\n", encoding="utf-8")
        if args.format in ("json", "both"):
            (out / f"{f.stem}.json").write_text(
                json.dumps(res.to_json(f.name, args.mode), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        routes = {}
        for p in res.pages:
            routes[p.route] = routes.get(p.route, 0) + 1
        bad = [p.page for p in res.pages if p.status in ("error", "cancelled") or p.note.startswith("OCR 失敗")]
        print(f"✓ {time.perf_counter() - t0:6.1f}s  {f.name}  分流 {routes}" + (f"  ⚠ 異常頁 {bad}" if bad else ""), flush=True)


if __name__ == "__main__":
    main()
