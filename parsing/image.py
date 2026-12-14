"""圖片檔：OCR + Gemma"""
import io
import time
from pathlib import Path

from inference import vlm_common as vc
from domain.result import PageResult, ParseResult, mark_stopped
from parsing.pdf import vlm_note
from parsing.tidy import tidy


def parse_image(path: Path, res: ParseResult, preview_dir: Path | None, workers: int, notify) -> None:
    from PIL import Image
    img = Image.open(path).convert("RGB")
    if preview_dir:
        img.save(preview_dir / "page_1.png")
        res.preview_pages = 1
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    pr = PageResult(page=1, route="vlm", reason="圖片檔", status="running", source_page=1,
                    meta={"width": img.width, "height": img.height})
    res.pages.append(pr)
    notify()
    if res.ctl.stopped():
        mark_stopped(pr, res.ctl.reason)
        return
    t0 = time.perf_counter()
    ocr_text = vc.ocr(buf.getvalue(), path.name)
    pr.note = "" if ocr_text else "OCR 失敗，只用 Gemma"
    info = {}
    pr.markdown = tidy(vc.vlm(buf.getvalue(), vc.PAGE_PROMPT, "", ocr_text, info=info))
    pr.note = "、".join(x for x in [pr.note, vlm_note(info)] if x)
    pr.status, pr.seconds = "done", time.perf_counter() - t0
    notify()
