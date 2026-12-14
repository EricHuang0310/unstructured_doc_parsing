"""
Docling 解析 docx/doc/pdf，文件內的每張圖片：Nemotron OCR 讀字 → Gemma 看圖整理（附 OCR 結果當校對參考），
描述寫回圖片在原文的位置（表格儲存格內的圖片也是）

- 圖片太小（Logo、圖示）不處理：短邊 < --min-side 像素
- PDF 走 Docling 標準 pipeline（版面 + TableFormer，不做 OCR），模型從 .venv/docling_models 讀取
- --no-ocr：只用 Gemma（對照組）

用法：HF_HUB_OFFLINE=1 CUDA_VISIBLE_DEVICES=1 .venv/bin/python vlm_pictures.py <檔案> [...] -o 輸出資料夾 [--workers 4]
"""
import argparse
import io
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling_core.types.doc import PictureItem
from docling_core.types.doc.document import DescriptionMetaField, PictureMeta

from inference import vlm_common as vc

from parsing.docling import ARTIFACTS, LOCAL_MODELS  # noqa: E402


def describe(png: bytes, name: str, use_ocr: bool) -> str:
    ocr_text = vc.ocr(png, name) if use_ocr else ""
    return vc.vlm(png, vc.PICTURE_PROMPT, ocr_text=ocr_text, max_tokens=2048)


def describe_drawing(png: bytes, name: str, shape_texts: list[str], edges: list[str] | None = None) -> str:
    """Excel 繪圖區塊（流程圖、截圖加標示）、Visio：OCR ＋ Gemma，圖形內的文字與連接關係當正確參考"""
    prompt = vc.DRAWING_PROMPT + (vc.SHAPE_HINT.format(text="\n".join(shape_texts)) if shape_texts else "")
    if edges:
        prompt += vc.EDGE_HINT.format(text="\n".join(edges))
    return vc.vlm(png, prompt, ocr_text=vc.ocr(png, name), max_tokens=4096)


def describe_pictures(doc, stem: str, workers: int = 4, min_side: int = 64, use_ocr: bool = True,
                      on_done=None, stopped=lambda: "") -> tuple[int, int, int]:
    """把 doc 內每張圖片的描述寫進 item.meta.description，回傳 (成功, 失敗, 未處理) 張數。
    - 單張失敗（逾時、服務錯誤）只影響那張：描述寫「（圖片描述失敗：…）」，不讓整份文件失敗
    - stopped()：回傳非空字串（如「使用者取消」）時，尚未開始的圖片不再處理，描述寫「（圖片未描述：…）」
    - on_done(完成數, 總數) 回報進度"""
    jobs = []
    for i, (item, _) in enumerate((x for x in doc.iterate_items() if isinstance(x[0], PictureItem)), 1):
        img = item.get_image(doc)
        if img is None or min(img.size) < min_side:
            continue
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="PNG")
        jobs.append((item, buf.getvalue(), f"{stem}_img{i}.png"))

    done = 0
    lock = threading.Lock()

    def run(job):
        nonlocal done
        reason = stopped()
        if reason:
            result = ("skip", f"（圖片未描述：{reason}）")
        else:
            try:
                result = ("ok", describe(job[1], job[2], use_ocr))
            except Exception as e:  # noqa: BLE001
                result = ("fail", f"（圖片描述失敗：{type(e).__name__}）")
        with lock:
            done += 1
            n = done
        if on_done:
            on_done(n, len(jobs))
        return result

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, jobs))
    for (item, _, _), (_, text) in zip(jobs, results):
        item.meta = item.meta or PictureMeta()
        item.meta.description = DescriptionMetaField(text=text, created_by=vc.VLM_MODEL)
    count = {k: sum(1 for r, _ in results if r == k) for k in ("ok", "fail", "skip")}
    return count["ok"], count["fail"], count["skip"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("inputs", nargs="+")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--workers", type=int, default=4, help="同時處理的圖片數（共用服務，別開太大）")
    ap.add_argument("--min-side", type=int, default=64, help="圖片短邊小於此像素視為圖示，不處理")
    ap.add_argument("--no-ocr", action="store_true", help="不附 OCR 結果（對照組）")
    args = ap.parse_args()

    pdf_opts = PdfPipelineOptions(artifacts_path=ARTIFACTS if LOCAL_MODELS else None, do_ocr=False, generate_picture_images=True, images_scale=2.0)
    conv = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_opts)})
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)

    for f in map(Path, args.inputs):
        t0 = time.perf_counter()
        doc = conv.convert(f).document
        n, _, _ = describe_pictures(doc, f.stem, args.workers, args.min_side, not args.no_ocr)

        md = doc.export_to_markdown(image_placeholder="", include_annotations=True)
        (out / f"{f.stem}.md").write_text(md, encoding="utf-8")
        print(f"✓ {time.perf_counter() - t0:6.1f}s  圖片描述 {n} 張  {f.name}", flush=True)


if __name__ == "__main__":
    main()
