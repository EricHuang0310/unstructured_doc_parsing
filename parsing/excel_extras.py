"""
Excel 工作表內的圖表與圖片

圖表：直接讀圖表定義（openpyxl），不看圖片
  - 類型、標題、座標軸標題、每個數列的名稱 / 類別 / 數值 → Markdown 表格（數字取自 Excel 存檔時的快取，必要時回查儲存格）
  - 再把這份數據交給 Gemma（純文字，不傳圖片）寫一到兩句重點說明，並標註「模型依數據產生」
  - Excel 2016 後的新式圖表（瀑布圖、樹狀圖等，存在 chartEx）openpyxl 讀不到，只計數標註

圖片與圖形（excel_drawings.py 讀 drawing XML，不用 openpyxl 的 ws._images）：
  - 流程圖、截圖加編號標示等「有圖形 / 箭頭 / 群組」的區塊 → LibreOffice 印成圖 → OCR ＋ Gemma（附圖形文字）
  - 單獨的圖片（含群組內、儲存格內圖片）→ 沿用 docx 的做法，Nemotron OCR 讀字 → Gemma 看圖整理（vlm_pictures.describe）
  - 太大的區塊（縮成一頁 < 50%）→ 逐張描述圖片＋列出圖形文字
"""
import io
import re
import zipfile
from pathlib import Path

from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries

from inference import vlm_common as vc

CHART_TYPES = {
    "LineChart": "折線圖", "LineChart3D": "立體折線圖", "BarChart": "長條圖", "BarChart3D": "立體長條圖",
    "PieChart": "圓餅圖", "PieChart3D": "立體圓餅圖", "DoughnutChart": "環圈圖", "AreaChart": "區域圖",
    "AreaChart3D": "立體區域圖", "ScatterChart": "散佈圖", "BubbleChart": "泡泡圖", "RadarChart": "雷達圖",
    "StockChart": "股價圖", "SurfaceChart": "曲面圖", "SurfaceChart3D": "立體曲面圖", "ProjectedPieChart": "子母圓餅圖",
}
MAX_POINTS = 200
MIN_IMAGE_SIDE = 64


# ---------------------------------------------------------------- 圖表

def _rich_text(t) -> str:
    """openpyxl 的 Title / Tx 物件 → 純文字"""
    if t is None:
        return ""
    tx = getattr(t, "tx", t)
    rich = getattr(tx, "rich", None)
    if rich is not None:
        return "".join(r.t or "" for p in rich.p for r in (p.r or [])).strip()
    ref = getattr(tx, "strRef", None)
    if ref is not None and ref.strCache is not None:
        return " ".join(str(p.v) for p in ref.strCache.pt).strip()
    return str(getattr(tx, "v", "") or "").strip()


def _ref_values(wb, formula: str | None) -> list:
    """'工作表'!$B$2:$B$6 → 儲存格的值（快取沒有時才用）"""
    if not formula or "!" not in formula:
        return []
    sheet, rng = formula.rsplit("!", 1)
    sheet = sheet.strip("'").replace("''", "'")
    if sheet not in wb.sheetnames:
        return []
    c1, r1, c2, r2 = range_boundaries(rng.replace("$", ""))
    ws = wb[sheet]
    return [v for row in ws.iter_rows(min_row=r1, max_row=r2, min_col=c1, max_col=c2, values_only=True) for v in row]


def _data(wb, ds) -> tuple[list, str]:
    """數列資料來源（numRef / strRef / numLit / strLit）→ (值, 參照位址)"""
    if ds is None:
        return [], ""
    for kind in ("numRef", "strRef"):
        ref = getattr(ds, kind, None)
        if ref is not None:
            cache = getattr(ref, "numCache" if kind == "numRef" else "strCache", None)
            if cache is not None and cache.pt:
                n = cache.ptCount or (max(p.idx for p in cache.pt) + 1)
                vals = [None] * n
                for p in cache.pt:
                    if p.idx < n:
                        vals[p.idx] = p.v
                return vals, ref.f or ""
            return _ref_values(wb, ref.f), ref.f or ""
    for kind in ("numLit", "strLit"):
        lit = getattr(ds, kind, None)
        if lit is not None:
            return [p.v for p in lit.pt], ""
    return [], ""


def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.10g}"
    return str(v).replace("|", "\\|").replace("\n", " ")


def chart_markdown(wb, ws, ch) -> tuple[str, str]:
    """回傳 (Markdown, 給模型寫摘要用的同一份文字)"""
    kind = type(ch).__name__
    title = _rich_text(ch.title) if ch.title else ""
    pos = ""
    try:
        f = ch.anchor._from
        pos = f"{get_column_letter(f.col + 1)}{f.row + 1}"
    except Exception:  # noqa: BLE001
        pass
    axes = []
    for name, ax in (("X 軸", getattr(ch, "x_axis", None)), ("Y 軸", getattr(ch, "y_axis", None))):
        t = _rich_text(ax.title) if ax is not None and getattr(ax, "title", None) else ""
        if t:
            axes.append(f"{name}：{t}")

    series, refs = [], []
    for i, s in enumerate(ch.series, 1):
        name = _rich_text(s.tx) if s.tx else ""
        if not name and s.tx is not None and getattr(s.tx, "strRef", None) is not None:
            # 沒有名稱快取（程式產生的檔案常見）→ 回查儲存格
            name = " ".join(str(v) for v in _ref_values(wb, s.tx.strRef.f) if v is not None)
        if kind in ("ScatterChart", "BubbleChart"):
            cats, cref = _data(wb, s.xVal)
            vals, vref = _data(wb, s.yVal)
        else:
            cats, cref = _data(wb, s.cat)
            vals, vref = _data(wb, s.val)
        series.append((name or f"數列{i}", cats, vals))
        refs += [r for r in (vref,) if r]

    head = f"### 圖表：{title or '（無標題）'}"
    meta = [f"類型：{CHART_TYPES.get(kind, kind)}"] + axes + ([f"位置：{pos}"] if pos else [])
    if refs:
        meta.append("資料來源：" + "、".join(dict.fromkeys(refs)))
    lines = [head, "", "｜".join(meta), ""]

    # 類別相同的數列併成一張表；不同的各自一張
    groups: list[tuple[list, list[tuple[str, list]]]] = []
    for name, cats, vals in series:
        for g in groups:
            if g[0] == cats:
                g[1].append((name, vals))
                break
        else:
            groups.append((cats, [(name, vals)]))
    xy = kind in ("ScatterChart", "BubbleChart")
    x_label = next((a.split("：", 1)[1] for a in axes if a.startswith("X 軸")), "X") if xy else "類別"
    for cats, cols in groups:
        n = max([len(cats)] + [len(v) for _, v in cols])
        if not n:
            continue
        lines.append("| " + " | ".join([x_label] + [c for c, _ in cols]) + " |")
        lines.append("|" + "---|" * (len(cols) + 1))
        for r in range(min(n, MAX_POINTS)):
            row = [_fmt(cats[r]) if r < len(cats) else str(r + 1)] + [_fmt(v[r]) if r < len(v) else "" for _, v in cols]
            lines.append("| " + " | ".join(row) + " |")
        if n > MAX_POINTS:
            lines.append(f"\n（共 {n} 個資料點，只列前 {MAX_POINTS} 個）")
        lines.append("")
    stats = series_stats(series)
    if stats:
        lines.append(f"數據摘要（程式計算）：{stats}")
    md = "\n".join(lines).strip()
    return md, md


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _trend(pts: list[tuple]) -> str:
    """整體走勢與反向區段，例如「整體上升，下降區段：2月→3月」"""
    diffs = [b[1] - a[1] for a, b in zip(pts, pts[1:])]
    up, down = sum(d > 0 for d in diffs), sum(d < 0 for d in diffs)
    if down == 0 and up:
        return "每一點都上升"
    if up == 0 and down:
        return "每一點都下降"
    main, rev, word = ("上升", "下降", lambda d: d < 0) if pts[-1][1] >= pts[0][1] else ("下降", "上升", lambda d: d > 0)
    segs, start = [], None
    for i, d in enumerate(diffs):
        if word(d) and start is None:
            start = i
        if (not word(d) or i == len(diffs) - 1) and start is not None:
            end = i + 1 if word(d) else i
            segs.append(f"{_fmt(pts[start][0])}→{_fmt(pts[end][0])}")
            start = None
    return f"起訖比較為{main}，{rev}區段：{'、'.join(segs[:8])}{'…' if len(segs) > 8 else ''}"


def series_stats(series: list[tuple[str, list, list]]) -> str:
    """程式計算的數據摘要（最高、最低、起訖），保證正確"""
    out = []
    for name, cats, vals in series:
        pts = [(cats[i] if i < len(cats) else i + 1, _num(v)) for i, v in enumerate(vals)]
        pts = [(c, v) for c, v in pts if v is not None]
        if not pts:
            continue
        hi = max(pts, key=lambda x: x[1])
        lo = min(pts, key=lambda x: x[1])
        part = f"{name}：最高 {_fmt(hi[1])}（{_fmt(hi[0])}）、最低 {_fmt(lo[1])}（{_fmt(lo[0])}）"
        if len(pts) > 2:
            part += f"、起 {_fmt(pts[0][1])}（{_fmt(pts[0][0])}）→ 迄 {_fmt(pts[-1][1])}（{_fmt(pts[-1][0])}）"
            part += "、" + _trend(pts)
        out.append(part)
    return "；".join(out)


def chart_ex_count(xlsx: Path) -> int:
    """openpyxl 讀不到的新式圖表（xl/charts/chartEx*.xml）數量"""
    try:
        with zipfile.ZipFile(xlsx) as z:
            return sum(1 for n in z.namelist() if re.match(r"xl/charts/chartEx\d*\.xml$", n))
    except Exception:  # noqa: BLE001
        return 0


# ---------------------------------------------------------------- 圖片

def sheet_images(ws) -> list[tuple[str, bytes]]:
    """工作表內的圖片 → [(位置, PNG)]；太小的圖示略過"""
    from PIL import Image
    out = []
    for img in getattr(ws, "_images", []):
        try:
            data = img._data()
            pil = Image.open(io.BytesIO(data)).convert("RGB")
        except Exception:  # noqa: BLE001
            continue
        if min(pil.size) < MIN_IMAGE_SIDE:
            continue
        pos = ""
        try:
            f = img.anchor._from
            pos = f"{get_column_letter(f.col + 1)}{f.row + 1}"
        except Exception:  # noqa: BLE001
            pass
        buf = io.BytesIO()
        pil.save(buf, format="PNG")
        out.append((pos, buf.getvalue()))
    return out


# ---------------------------------------------------------------- 一個工作表的所有附加內容

def _drawing_items(xlsx: Path, ws, stem: str) -> tuple[list[tuple], list[str]]:
    """工作表的繪圖物件 → 要處理的項目 [(排序鍵, 類型, 位置, png, 圖形文字)] 與說明；類型：drawing / picture / cell
    詳見 excel_drawings.py"""
    import shutil

    from parsing import excel_drawings as ed
    from conversion.proc_util import run_killable

    items, notes = [], []
    with zipfile.ZipFile(xlsx) as z:
        part = ed.sheet_paths(z).get(ws.title)
        if not part:
            return items, notes
        blocks = ed.blocks(ed.read_objects(z, part, ws))
        cells = ed.in_cell_images(z, part)
    render = [b for b in blocks if b.needs_render and b.scale >= ed.MIN_SCALE]
    too_big = [b for b in blocks if b.needs_render and b.scale < ed.MIN_SCALE]
    pngs = None
    if render:
        try:
            pngs = ed.render_blocks(xlsx, ws.title, [b.ref for b in render],
                                    shutil.which("soffice") or shutil.which("libreoffice"), run_killable)
        except Exception as e:  # noqa: BLE001
            notes.append(f"圖形區塊轉圖失敗（{type(e).__name__}），改逐張描述圖片")
        if pngs is None and not notes:
            notes.append("圖形區塊轉圖失敗（頁數不符），改逐張描述圖片")
    if pngs:
        for b, png in zip(render, pngs):
            items.append(((b.box[1], b.box[0]), "drawing", b.ref, png, b.texts))
    else:
        too_big += render
    if too_big:
        notes.append(f"大型圖形區塊 {len(too_big)} 個（{'、'.join(b.ref for b in too_big)}）只逐張描述圖片並列出圖形文字")
    rendered = {id(b) for b in render} if pngs else set()
    big = {id(b) for b in too_big}
    unreadable = 0
    for b in blocks:
        if id(b) in rendered:
            continue
        if id(b) in big and b.texts:
            items.append(((b.box[1], b.box[0]), "text", b.ref, None, b.texts))
        for o in sorted(b.objs, key=lambda o: (o.rect[1], o.rect[0])):
            for img in o.images:
                png = ed.png_of(img)
                if png is None:
                    unreadable += 1
                    continue
                pos = f"{get_column_letter(o.box[0] + 1)}{o.box[1] + 1}"
                items.append(((o.box[1], o.box[0]), "picture", pos, png, []))
    for cell, data in cells:
        png = ed.png_of(data)
        if png:
            c, r = range_boundaries(cell)[:2]
            items.append(((r - 1, c - 1), "cell", cell, png, []))
    if unreadable:
        notes.append(f"無法讀取的圖片格式（EMF / WMF 等）或過小圖示 {unreadable} 張，未描述")
    items.sort(key=lambda x: x[0])
    return items, notes


def sheet_extras(wb, ws, stem: str, pool, xlsx: Path | None = None) -> tuple[str, list[str]]:
    """回傳 (附加在工作表結果後面的 Markdown, 說明)；圖表摘要與圖片描述用 pool 平行處理
    xlsx：活頁簿路徑，用來讀繪圖物件（群組內圖片、流程圖等圖形、儲存格內圖片）；沒給時退回 openpyxl 只讀一般圖片"""
    from inference.vlm_pictures import describe, describe_drawing

    notes, parts = [], []
    charts = list(getattr(ws, "_charts", []))
    chart_md = [chart_markdown(wb, ws, ch) for ch in charts]
    summaries = [pool.submit(vc.llm, vc.CHART_SUMMARY_PROMPT + text) for _, text in chart_md]
    if xlsx is not None:
        items, notes = _drawing_items(xlsx, ws, stem)
    else:
        items = [((0, i), "picture", pos, png, []) for i, (pos, png) in enumerate(sheet_images(ws))]
    futs = []
    for i, (_, kind, pos, png, texts) in enumerate(items, 1):
        name = f"{stem}_{ws.title}_{pos or i}.png"
        if kind == "drawing":
            futs.append(pool.submit(describe_drawing, png, name, texts))
        elif kind == "text":
            futs.append(None)
        else:
            futs.append(pool.submit(describe, png, name, True))

    for (md, _), fut in zip(chart_md, summaries):
        try:
            summary = fut.result()
            parts.append(f"{md}\n\n說明（模型依數據產生）：{summary}")
        except Exception as e:  # noqa: BLE001
            parts.append(md)
            notes.append(f"圖表摘要失敗：{type(e).__name__}")
    heads = {"drawing": "圖形", "picture": "圖片", "cell": "儲存格內圖片", "text": "圖形文字"}
    failed = {}
    for (_, kind, pos, _, texts), fut in zip(items, futs):
        head = f"### {heads[kind]}{'（位置 ' + pos + '）' if pos else ''}"
        if fut is None:
            parts.append(head + "\n\n" + "\n".join(f"- {t}" for t in texts))
            continue
        try:
            parts.append(f"{head}\n\n{fut.result()}")
        except Exception as e:  # noqa: BLE001
            failed[heads[kind]] = failed.get(heads[kind], 0) + 1
            if kind == "drawing" and texts:  # 描述失敗時至少保留圖形文字
                parts.append(head + "\n\n（圖形描述失敗，以下為圖形文字）\n" + "\n".join(f"- {t}" for t in texts))
    notes += [f"{k}描述失敗 {v} 個" for k, v in failed.items()]
    if charts:
        notes.append(f"圖表 {len(charts)} 個")
    counts = {}
    for _, kind, *_ in items:
        if kind != "text":
            counts[heads[kind]] = counts.get(heads[kind], 0) + 1
    notes += [f"{k} {v} 個" for k, v in counts.items()]
    return ("\n\n" + "\n\n".join(parts)) if parts else "", notes
