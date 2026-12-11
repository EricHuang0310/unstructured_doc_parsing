"""Excel：Docling 逐工作表；圖表、圖形、內嵌物件"""
import html
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from conversion.soffice import SOFFICE, soffice_convert
from domain.result import PageResult, ParseResult, mark_stopped
from parsing.container import parse_child
from parsing.docling import docling_any
from parsing.tidy import tidy


SHEET_PREVIEW_ROWS = 300   # 網頁左側工作表預覽上限
SHEET_PREVIEW_COLS = 40


def sheet_html(ws) -> tuple[str, str]:
    """工作表 → HTML 預覽（含欄列標頭、合併儲存格），回傳 (html, 截斷說明)"""
    from openpyxl.utils import get_column_letter
    n_rows, n_cols = ws.max_row or 0, ws.max_column or 0
    rows, cols = min(n_rows, SHEET_PREVIEW_ROWS), min(n_cols, SHEET_PREVIEW_COLS)
    spans, covered = {}, set()
    for rng in ws.merged_cells.ranges:
        r1, c1, r2, c2 = rng.min_row, rng.min_col, rng.max_row, rng.max_col
        spans[(r1, c1)] = (r2 - r1 + 1, c2 - c1 + 1)
        covered |= {(r, c) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)} - {(r1, c1)}
    out = ['<table class="sheet"><thead><tr><th></th>']
    out += [f"<th>{get_column_letter(c)}</th>" for c in range(1, cols + 1)]
    out.append("</tr></thead><tbody>")
    for r, row in enumerate(ws.iter_rows(min_row=1, max_row=rows, max_col=cols, values_only=True), 1):
        out.append(f"<tr><th>{r}</th>")
        for c, v in enumerate(row, 1):
            if (r, c) in covered:
                continue
            rs, cs = spans.get((r, c), (1, 1))
            attr = (f' rowspan="{min(rs, rows - r + 1)}"' if rs > 1 else "") + (f' colspan="{min(cs, cols - c + 1)}"' if cs > 1 else "")
            text = "" if v is None else html.escape(str(v)).replace("\n", "<br>")
            out.append(f"<td{attr}>{text}</td>")
        out.append("</tr>")
    out.append("</tbody></table>")
    cut = []
    if n_rows > rows:
        cut.append(f"只顯示前 {rows} 列（共 {n_rows} 列）")
    if n_cols > cols:
        cut.append(f"只顯示前 {cols} 欄（共 {n_cols} 欄）")
    return "".join(out), "，".join(cut)


def parse_excel(path: Path, res: ParseResult, workers: int, notify, work: Path,
                preview_dir: Path | None = None, mode: str = "auto", depth: int = 0) -> None:
    """Excel：Docling 每個工作表一頁（含空白與隱藏工作表；隱藏工作表 Docling 不輸出內容）
    圖表讀定義取數據 + Gemma 依數據寫摘要；圖片與圖形走 OCR + Gemma（excel_extras.py / excel_drawings.py）
    內嵌物件（embedded_objects.py）：Visio 附在所在工作表後面；內嵌的 Word / Excel / PDF 等遞迴解析，另列在最後"""
    import hashlib

    import openpyxl

    from parsing import embedded_objects as eo
    from parsing import excel_extras as xe
    from conversion.proc_util import run_killable

    embeds, seen = [], set()
    for e in eo.extract(path):  # 用原檔：.xls 轉 xlsx 時 LibreOffice 會把內嵌物件丟掉
        h = hashlib.md5(e.data).hexdigest()
        if h not in seen:
            seen.add(h)
            embeds.append(e)
    visio = [e for e in embeds if e.kind == "Visio 繪圖"]
    others = [e for e in embeds if e.kind != "Visio 繪圖"]

    res.message = "讀取活頁簿"
    notify()
    xlsx = soffice_convert(path, "xlsx", work) if path.suffix.lower() in (".xls", ".ods") else path
    wb = openpyxl.load_workbook(xlsx, data_only=True)  # data_only：顯示公式的計算結果
    res.verify_source = ("xlsx", xlsx)
    for i, ws in enumerate(wb.worksheets, 1):
        preview, cut = sheet_html(ws)
        notes = [cut] if cut else []
        if ws.sheet_state != "visible":
            notes.append("隱藏工作表（Docling 不輸出內容）")
        res.pages.append(PageResult(page=i, route="excel", title=f"工作表「{ws.title}」",
                                    reason=f"{ws.max_row} 列 × {ws.max_column} 欄", status="running",
                                    note="、".join(notes), preview_html=preview, source_page=i,
                                    meta={"sheet": ws.title, "rows": ws.max_row, "cols": ws.max_column,
                                          "hidden": ws.sheet_state != "visible"}))
    n_ex = xe.chart_ex_count(xlsx)
    if n_ex:
        res.message = f"另有 {n_ex} 個新式圖表（瀑布圖、樹狀圖等）無法解析"
    notify()
    if res.ctl.stopped():
        for p in res.pages:
            mark_stopped(p, res.ctl.reason)
        return
    t0 = time.perf_counter()
    doc = docling_any(xlsx)
    # Docling 也會把圖表轉成表格，但沒有座標軸、資料來源與摘要；移除，改用 excel_extras 的版本
    charts = [pic for pic in doc.pictures if pic.meta is not None and pic.meta.tabular_chart is not None]
    captions = [c.resolve(doc) for pic in charts for c in pic.captions]
    if charts:
        doc.delete_items(node_items=charts + captions)
    for p in res.pages:
        p.markdown = tidy(doc.export_to_markdown(page_no=p.page)) if p.page in doc.pages else ""
    base = (time.perf_counter() - t0) / max(1, len(res.pages))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for p, ws in zip(res.pages, wb.worksheets):
            t1 = time.perf_counter()
            if getattr(ws, "_charts", None) or getattr(ws, "_images", None):
                res.message = f"圖表與圖片：工作表「{ws.title}」"
                notify()
            if res.ctl.stopped():
                has = getattr(ws, "_charts", None) or getattr(ws, "_images", None)
                extra, notes = "", ([f"圖表與圖片未處理：{res.ctl.reason}"] if has else [])
            else:
                try:
                    extra, notes = xe.sheet_extras(wb, ws, path.stem, pool, xlsx)
                except Exception as e:  # noqa: BLE001  單一工作表的圖表 / 圖形出錯不讓整份失敗，儲存格內容照常保留
                    extra, notes = "", [f"圖表與圖形處理失敗（{type(e).__name__}: {str(e)[:80]}），只輸出儲存格內容"]
                names = {w.title for w in wb.worksheets}
                mine = [e for e in visio if e.sheet == ws.title or (p is res.pages[0] and e.sheet not in names)]
                for e in mine:  # 所在工作表判斷不出來的，附在第一個工作表
                    res.message = f"內嵌 Visio：工作表「{ws.title}」"
                    notify()
                    try:
                        extra += "\n\n" + "\n\n".join(eo.describe_visio(e, work, SOFFICE, run_killable))
                        notes.append("內嵌 Visio 繪圖 1 個")
                    except Exception as ex:  # noqa: BLE001
                        notes.append(f"內嵌 Visio 繪圖解析失敗：{type(ex).__name__}")
            p.markdown = (p.markdown + extra).strip()
            if not p.markdown and ws.sheet_state == "visible":
                notes.append("空白工作表")
            p.note = "、".join([n for n in [p.note] + notes if n])
            p.status, p.seconds = "done", base + time.perf_counter() - t1
            notify()
    for i, e in enumerate(others, 1):  # 內嵌的 Word / Excel / PDF 等：與郵件附件相同，遞迴解析
        if res.ctl.stopped():
            break
        sub_dir = work / f"emb{i}"
        sub_dir.mkdir(parents=True, exist_ok=True)
        f = sub_dir / e.name
        f.write_bytes(e.data)
        where = f"工作表「{e.sheet}」" if e.sheet else ""
        res.message = f"內嵌物件 {i}/{len(others)}：{e.name}"
        notify()
        before = len(res.pages)
        parse_child(res, f, f"{where}內嵌{e.kind or '物件'}「{e.name}」", e.name, f"e{i}", "excel",
                    preview_dir, mode, workers, depth, notify)
        for sp in res.pages[before:]:
            if sp.status == "done" and not sp.markdown.strip():
                sp.note = "、".join(x for x in ["內容為空白", sp.note] if x)
    res.message = f"另有 {n_ex} 個新式圖表（瀑布圖、樹狀圖等）無法解析" if n_ex else ""
    notify()
