"""Word 類（doc / docx / odt / rtf）：接受修訂 → 表單型版面重組或 Docling → 圖片描述"""
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from conversion.render import PREVIEW_MAX_PAGES, render_previews
from conversion.soffice import soffice_convert
from domain.result import PageResult, ParseResult, mark_stopped
from parsing.docling import docling_any
from parsing.revisions import accept_file, has_revisions
from parsing.tidy import tidy


FORM_MIN_COVERAGE = 0.9  # 表單版面重組至少要涵蓋原檔九成的文字，否則退回 Docling
PREVIEW_TIMEOUT = 120   # Word 轉 PDF 預覽的上限（秒）；只影響網頁左側預覽


def _describe_form_pictures(docx: Path, stem: str, workers: int, progress, ctl) -> tuple[int, int, int, list[str]]:
    """表單型 Word 的嵌入圖片 → OCR + Gemma 描述；回傳 (成功, 失敗, 未處理, 描述清單)；單張失敗不影響整份"""
    from parsing import form_docx
    from inference import vlm_pictures
    pics = form_docx.pictures(docx)
    if not pics:
        return 0, 0, 0, []
    done = [0]
    lock = threading.Lock()

    def run(item):
        name, png = item
        if ctl.stopped():
            return "skip", f"（圖片未描述：{ctl.reason}）"
        try:
            out = "ok", vlm_pictures.describe(png, f"{stem}_{name}", True)
        except Exception as e:  # noqa: BLE001
            out = "fail", f"（圖片描述失敗：{type(e).__name__}）"
        with lock:
            done[0] += 1
            progress(done[0], len(pics))
        return out

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, pics))
    count = {k: sum(1 for r, _ in results if r == k) for k in ("ok", "fail", "skip")}
    return count["ok"], count["fail"], count["skip"], [t for _, t in results]


def parse_word(path: Path, res: ParseResult, preview_dir: Path | None, workers: int, notify, work: Path) -> None:

    from inference.vlm_pictures import describe_pictures

    res.kind = "flow"
    pr = PageResult(page=1, route="docx", reason="Word 文件：接受修訂 → Docling 讀 XML → 圖片 OCR + Gemma", status="running")
    res.pages.append(pr)
    t0 = time.perf_counter()

    res.message = "轉檔中"
    notify()
    docx = soffice_convert(path, "docx:MS Word 2007 XML", work) if path.suffix.lower() != ".docx" else path
    accepted = work / f"accepted_{docx.stem}.docx"
    revised = has_revisions(docx)
    if revised:
        accept_file(docx, accepted)
    else:
        shutil.copy2(docx, accepted)
    res.verify_source = ("docx", accepted)
    notes = ["已接受追蹤修訂" if revised else "無追蹤修訂"]

    # 表單型 Word（PDF 轉成、大量依頁面定位的文字方塊）：依版面座標重組（form_docx.py）；涵蓋率不足或失敗就照舊用 Docling
    form_md, form_info = "", None
    try:
        from parsing import form_docx
        if form_docx.is_form(accepted):
            form_md, form_info = form_docx.convert(accepted)
            if form_info["coverage"] < FORM_MIN_COVERAGE:
                notes.append(f"表單版面重組只涵蓋 {form_info['coverage']:.0%} 的文字，改用一般解析")
                form_md, form_info = "", None
    except Exception as e:  # noqa: BLE001
        notes.append(f"表單版面重組失敗（{type(e).__name__}），改用一般解析")
        form_md, form_info = "", None
    if form_info:
        pr.reason = "Word 表單：接受修訂 → 依版面座標重組文字方塊與段落 → 圖片 OCR + Gemma"
        notes.append(f"表單型文件，依版面座標重組（文字方塊 {form_info['text_boxes']} 個）")

    if preview_dir and form_info:  # 表單型轉 PDF 一頁要 4–6 分鐘（文字方塊內的表格），必定超過預覽上限，直接略過
        notes.append("表單型文件轉預覽太慢，未產生預覽")
    elif preview_dir:  # 網頁左側預覽：失敗或逾時不影響解析結果
        res.message = "產生預覽"
        notify()
        try:
            res.preview_pages = render_previews(soffice_convert(accepted, "pdf", work, timeout=PREVIEW_TIMEOUT), preview_dir)
            if res.preview_pages >= PREVIEW_MAX_PAGES:
                notes.append(f"預覽只顯示前 {PREVIEW_MAX_PAGES} 頁")
        except Exception as e:  # noqa: BLE001
            notes.append(f"無法產生預覽（{type(e).__name__}），不影響解析結果")
        notify()

    if res.ctl.stopped():
        mark_stopped(pr, res.ctl.reason)
        return

    def progress(done, total):
        res.message = f"圖片描述 {done}/{total}"
        notify()

    if form_info:
        # 表單路線不跑 Docling：它會把每個文字方塊圖形轉成圖片（19-1101108.docx：39 張、147 秒），內容與重組的文字重複；
        # 只描述真正嵌入的圖片（word/media）
        n, n_fail, n_skip, pics = _describe_form_pictures(accepted, path.stem, workers, progress, res.ctl)
        pr.markdown = tidy(form_md + "".join(f"\n\n### 圖片 {i}\n\n{t}" for i, t in enumerate(pics, 1)))
    else:
        res.message = "Docling 解析"
        notify()
        doc = docling_any(accepted)
        n, n_fail, n_skip = describe_pictures(doc, path.stem, workers=workers, on_done=progress, stopped=res.ctl.stopped)
        pr.markdown = tidy(doc.export_to_markdown(image_placeholder="", include_annotations=True))
    notes.append(f"圖片描述 {n} 張")
    if n_fail:
        notes.append(f"圖片描述失敗 {n_fail} 張")
    if n_skip:
        notes.append(f"圖片未描述 {n_skip} 張（{res.ctl.reason}）")
    pr.status, pr.seconds, pr.note = "done", time.perf_counter() - t0, "、".join(notes)
    pr.meta = {"revisions_accepted": revised, "pictures_described": n}
    if form_info:
        pr.meta["form_layout"] = form_info
    res.message = ""
    notify()
