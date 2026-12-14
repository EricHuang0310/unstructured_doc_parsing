"""
Excel 工作表的繪圖物件：圖片、圖形（流程圖方塊、說明框）、接點（箭頭）、群組、儲存格內圖片

為什麼不用 openpyxl 的 ws._images：
  - 群組裡的圖片讀不到（A-01-01-001 印鑑作業：36 張只讀到 19 種）
  - 圖形與接點完全不讀（A-01 流程圖 19 個方塊、15 條箭頭，Docling 輸出 0/19）
  - 「放在儲存格內」的圖片（Excel 365，xl/richData）讀不到

做法：
  1. 讀 drawing XML，每個最上層錨點（anchor）是一個物件，算出它佔的儲存格範圍
  2. 範圍重疊或相鄰的物件併成一個區塊（流程圖的方塊與箭頭、截圖與編號標示會在同一塊）
  3. 區塊有圖形 / 接點 / 群組 → LibreOffice 把每個區塊各印成一頁（列印範圍＋縮放成一頁）→ OCR ＋ Gemma，
     圖形內的文字一併給 Gemma 當正確文字參考
     區塊只有圖片 → 每張圖照舊 OCR ＋ Gemma
     區塊只有無文字的圖形（裝飾線、框）→ 略過
"""
import io
import re
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from lxml import etree
from openpyxl.utils import get_column_letter

NS = {
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "pr": "http://schemas.openxmlformats.org/package/2006/relationships",
    "rv": "http://schemas.microsoft.com/office/spreadsheetml/2017/richdata",
    "rvr": "http://schemas.microsoft.com/office/spreadsheetml/2022/richvaluerel",
}
EMU_PER_PX = 9525
TOUCH_EMU = 6 * EMU_PER_PX   # 間隔 6px 內視為相連（箭頭接到方塊、編號貼在截圖旁）
MIN_IMAGE_SIDE = 64
RENDER_DPI = 300
MAX_RENDER_DPI = 600
TARGET_SIDE = 1800           # 區塊圖太小時提高 DPI，讓長邊至少約這麼多像素
EMU_PER_CM = 360000
PAGE_CM = (27.7, 19.0)       # A4 橫向扣掉邊界的可印範圍（約）
MIN_SCALE = 0.5              # 縮成一頁要小於 50% 才放得下的區塊（例如整張工作表的大型截圖拼貼）不印，改逐張描述
SOFFICE_TIMEOUT = 300


@dataclass
class Obj:
    kind: str                       # pic / shape / connector / group / chart / other
    box: tuple[int, int, int, int]  # (起欄, 起列, 迄欄, 迄列)，0 起算、含頭尾
    rect: tuple[float, float, float, float] = (0, 0, 0, 0)  # 實際位置（EMU）：左、上、右、下
    text: str = ""
    images: list[bytes] = field(default_factory=list)


@dataclass
class Block:
    objs: list[Obj]

    @property
    def box(self) -> tuple[int, int, int, int]:
        return (min(o.box[0] for o in self.objs), min(o.box[1] for o in self.objs),
                max(o.box[2] for o in self.objs), max(o.box[3] for o in self.objs))

    @property
    def ref(self) -> str:
        c0, r0, c1, r1 = self.box
        return f"{get_column_letter(c0 + 1)}{r0 + 1}:{get_column_letter(c1 + 1)}{r1 + 1}"

    @property
    def needs_render(self) -> bool:
        kinds = {o.kind for o in self.objs}
        has_text = any(o.text for o in self.objs if o.kind in ("shape", "group"))
        return bool(has_text or "connector" in kinds or "group" in kinds
                    or ("pic" in kinds and kinds & {"shape", "connector"}))

    @property
    def texts(self) -> list[str]:
        """圖形文字，依位置（上到下、左到右）"""
        return [o.text for o in sorted(self.objs, key=lambda o: (o.rect[1], o.rect[0])) if o.text]

    @property
    def scale(self) -> float:
        """縮成一頁 A4 橫向需要的比例（1 = 不用縮）"""
        w = (max(o.rect[2] for o in self.objs) - min(o.rect[0] for o in self.objs)) / EMU_PER_CM
        h = (max(o.rect[3] for o in self.objs) - min(o.rect[1] for o in self.objs)) / EMU_PER_CM
        return min(1.0, PAGE_CM[0] / max(w, 0.01), PAGE_CM[1] / max(h, 0.01))


# ---------------------------------------------------------------- 套件內部路徑

def _xml(z: zipfile.ZipFile, name: str):
    return etree.fromstring(z.read(name))


def _rels(z: zipfile.ZipFile, part: str) -> dict[str, str]:
    """part 的關聯 → {rId: 套件內絕對路徑}"""
    d, base = part.rsplit("/", 1)
    rel = f"{d}/_rels/{base}.rels"
    if rel not in z.namelist():
        return {}
    out = {}
    for r in _xml(z, rel).findall("pr:Relationship", NS):
        t = r.get("Target", "")
        if r.get("TargetMode") == "External":
            continue
        path = t.lstrip("/") if t.startswith("/") else _norm(f"{d}/{t}")
        out[r.get("Id")] = path
    return out


def _norm(p: str) -> str:
    parts = []
    for s in p.split("/"):
        if s == "..":
            parts and parts.pop()
        elif s and s != ".":
            parts.append(s)
    return "/".join(parts)


def sheet_paths(z: zipfile.ZipFile) -> dict[str, str]:
    """工作表名稱 → xl/worksheets/sheetN.xml"""
    rels = _rels(z, "xl/workbook.xml")
    return {s.get("name"): rels.get(s.get(f"{{{NS['r']}}}id"), "")
            for s in _xml(z, "xl/workbook.xml").iterfind("m:sheets/m:sheet", NS)}


# ---------------------------------------------------------------- 位置換算

class _Grid:
    """EMU 位移 ↔ 儲存格；只用來估計 oneCellAnchor / absoluteAnchor 佔到哪一格"""

    def __init__(self, ws):
        self.ws = ws
        fmt = ws.sheet_format
        width = fmt.defaultColWidth or ((fmt.baseColWidth or 8) + 0.43)
        self.col_px = int(width * 7 + 5)
        self.row_px = (fmt.defaultRowHeight or 15) * 96 / 72

    def col_w(self, c: int) -> float:
        d = self.ws.column_dimensions.get(get_column_letter(c + 1))
        return (d.width * 7 + 5) * EMU_PER_PX if d is not None and d.width else self.col_px * EMU_PER_PX

    def row_h(self, r: int) -> float:
        d = self.ws.row_dimensions.get(r + 1)
        return (d.height * 96 / 72) * EMU_PER_PX if d is not None and d.height else self.row_px * EMU_PER_PX

    def x(self, col: int, off: float = 0) -> float:
        return sum(self.col_w(c) for c in range(col)) + off

    def y(self, row: int, off: float = 0) -> float:
        return sum(self.row_h(r) for r in range(row)) + off

    def walk(self, start: int, off: float, length: float, size) -> int:
        pos, i = off + length, start
        while i < start + 2000:
            s = size(i)
            if pos <= s:
                return i
            pos -= s
            i += 1
        return i


def _box(anchor, grid: _Grid):
    """回傳 (儲存格範圍, EMU 矩形)；無法判斷回 None"""
    def pt(tag):
        el = anchor.find(f"xdr:{tag}", NS)
        if el is None:
            return None
        return tuple(int(el.findtext(f"xdr:{k}", "0", NS)) for k in ("col", "colOff", "row", "rowOff"))

    tag = etree.QName(anchor).localname
    f = pt("from")
    ext = anchor.find("xdr:ext", NS)
    cx, cy = (int(ext.get("cx", 0)), int(ext.get("cy", 0))) if ext is not None else (0, 0)
    if tag == "twoCellAnchor":
        t = pt("to")
        if f is None or t is None:
            return None
        rect = (grid.x(f[0], f[1]), grid.y(f[2], f[3]), grid.x(t[0], t[1]), grid.y(t[2], t[3]))
        return (f[0], f[2], max(f[0], t[0]), max(f[2], t[2])), rect
    if tag == "oneCellAnchor" and f is not None:
        x0, y0 = grid.x(f[0], f[1]), grid.y(f[2], f[3])
        box = (f[0], f[2], grid.walk(f[0], f[1], cx, grid.col_w), grid.walk(f[2], f[3], cy, grid.row_h))
        return box, (x0, y0, x0 + cx, y0 + cy)
    if tag == "absoluteAnchor":
        pos = anchor.find("xdr:pos", NS)
        x, y = (int(pos.get("x", 0)), int(pos.get("y", 0))) if pos is not None else (0, 0)
        box = (grid.walk(0, 0, x, grid.col_w), grid.walk(0, 0, y, grid.row_h),
               grid.walk(0, 0, x + cx, grid.col_w), grid.walk(0, 0, y + cy, grid.row_h))
        return box, (x, y, x + cx, y + cy)
    return None


# ---------------------------------------------------------------- 讀物件

def _text(el) -> str:
    paras = []
    for p in el.iter(f"{{{NS['a']}}}p"):
        s = "".join(t.text or "" for t in p.iter(f"{{{NS['a']}}}t")).strip()
        if s:
            paras.append(s)
    return " ".join(paras)


def read_objects(z: zipfile.ZipFile, sheet_part: str, ws) -> list[Obj]:
    drawing = next((p for p in _rels(z, sheet_part).values() if "/drawings/" in p and p.endswith(".xml")), None)
    if not drawing or drawing not in z.namelist():
        return []
    rels = _rels(z, drawing)
    grid = _Grid(ws)
    objs = []
    for anchor in _xml(z, drawing):
        if etree.QName(anchor).localname not in ("twoCellAnchor", "oneCellAnchor", "absoluteAnchor"):
            continue
        got = _box(anchor, grid)
        if got is None:
            continue
        box, rect = got
        # mc:AlternateContent 包住的內容：取第一個 Choice / Fallback 裡的元素
        body = None
        for child in anchor:
            name = etree.QName(child).localname
            if name in ("from", "to", "ext", "pos", "clientData"):
                continue
            body = child
            if name == "AlternateContent":
                body = next((g for c in child for g in c), child)
            break
        if body is None:
            continue
        name = etree.QName(body).localname
        kind = {"pic": "pic", "sp": "shape", "cxnSp": "connector", "grpSp": "group", "graphicFrame": "chart"}.get(name, "other")
        images = []
        for blip in body.iter(f"{{{NS['a']}}}blip"):
            target = rels.get(blip.get(f"{{{NS['r']}}}embed", ""))
            if target and target in z.namelist():
                images.append(z.read(target))
        objs.append(Obj(kind=kind, box=box, rect=rect, text=_text(body) if kind != "pic" else "", images=images))
    return objs


def blocks(objs: list[Obj]) -> list[Block]:
    """實際位置重疊或貼齊（間隔 TOUCH_EMU 內）的物件併成一塊；圖表另外處理，不參與"""
    items = [o for o in objs if o.kind != "chart"]
    parent = list(range(len(items)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def near(a, b):
        g = TOUCH_EMU
        return a[0] <= b[2] + g and b[0] <= a[2] + g and a[1] <= b[3] + g and b[1] <= a[3] + g

    def share_cell(a, b):
        return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if near(items[i].rect, items[j].rect):
                parent[find(i)] = find(j)
    # 第二輪：列印範圍只能是整格，佔到同一格的區塊一定會印在一起 → 併成一塊，避免同一畫面描述兩次
    changed = True
    while changed:
        changed = False
        groups: dict[int, list[int]] = {}
        for i in range(len(items)):
            groups.setdefault(find(i), []).append(i)
        boxes = {k: Block([items[i] for i in v]).box for k, v in groups.items()}
        keys = list(boxes)
        for a in range(len(keys)):
            for b in range(a + 1, len(keys)):
                if find(keys[a]) != find(keys[b]) and share_cell(boxes[keys[a]], boxes[keys[b]]):
                    parent[find(keys[a])] = find(keys[b])
                    changed = True
    groups: dict[int, list[Obj]] = {}
    for i, o in enumerate(items):
        groups.setdefault(find(i), []).append(o)
    out = [Block(g) for g in groups.values()]
    out.sort(key=lambda b: (b.box[1], b.box[0]))
    return out


def png_of(data: bytes) -> bytes | None:
    """轉 PNG；EMF / WMF 等 PIL 打不開的格式、太小的圖示回 None"""
    from PIL import Image
    try:
        im = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    if min(im.size) < MIN_IMAGE_SIDE:
        return None
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- 儲存格內圖片（Excel 365「放在儲存格內」）

def in_cell_images(z: zipfile.ZipFile, sheet_part: str) -> list[tuple[str, bytes]]:
    """儲存格 vm="n" → metadata valueMetadata → futureMetadata rvb i → rdrichvalue 第一個值 → richValueRel → 圖檔"""
    names = set(z.namelist())
    need = {"xl/metadata.xml", "xl/richData/rdrichvalue.xml", "xl/richData/richValueRel.xml"}
    if not need <= names:
        return []
    try:
        meta = _xml(z, "xl/metadata.xml")
        types = [t.get("name") for t in meta.iterfind("m:metadataTypes/m:metadataType", NS)]
        fut = meta.find("m:futureMetadata[@name='XLRICHVALUE']", NS)
        rvb = [int(b.find(".//rv:rvb", NS).get("i")) if b.find(".//rv:rvb", NS) is not None else None
               for b in (fut.iterfind("m:bk", NS) if fut is not None else [])]
        vm = []  # valueMetadata 第 n 個（1 起算）→ rich value 索引
        for bk in meta.iterfind("m:valueMetadata/m:bk", NS):
            rc = bk.find("m:rc", NS)
            t, v = int(rc.get("t")), int(rc.get("v"))
            vm.append(rvb[v] if 0 < t <= len(types) and types[t - 1] == "XLRICHVALUE" and v < len(rvb) else None)
        values = [[x.text for x in rv.iterfind("rv:v", NS)] for rv in _xml(z, "xl/richData/rdrichvalue.xml").iterfind("rv:rv", NS)]
        rel_ids = [r.get(f"{{{NS['r']}}}id") for r in _xml(z, "xl/richData/richValueRel.xml").iterfind("rvr:rel", NS)]
        rel_map = _rels(z, "xl/richData/richValueRel.xml")
        out = []
        for cell, n in re.findall(rb'<c r="([A-Z]+\d+)"[^>]*?\svm="(\d+)"', z.read(sheet_part)):
            k = int(n) - 1
            i = vm[k] if 0 <= k < len(vm) else None
            if i is None or i >= len(values) or not values[i]:
                continue
            j = int(values[i][0])
            target = rel_map.get(rel_ids[j]) if j < len(rel_ids) else None
            if target in names:
                out.append((cell.decode(), z.read(target)))
        return out
    except Exception:  # noqa: BLE001
        return []


# ---------------------------------------------------------------- 區塊印成圖片

def _quote(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def render_blocks(xlsx: Path, sheet: str, refs: list[str], soffice: str, run) -> list[bytes] | None:
    """複製活頁簿、只留這個工作表，列印範圍設為各區塊（每塊一頁、縮放成一頁），LibreOffice 轉 PDF 再轉 PNG。
    頁數與區塊數不符時回 None（呼叫端改用逐張圖片）。run = proc_util.run_killable"""
    import pypdfium2 as pdfium
    from PIL import Image, ImageOps

    with zipfile.ZipFile(xlsx) as z, tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        part = sheet_paths(z).get(sheet)
        if not part:
            return None
        area = ",".join(f"{_quote(sheet)}!" + "$" + re.sub(r"(\d+)", r"$\1", r.split(":")[0]) + ":$"
                        + re.sub(r"(\d+)", r"$\1", r.split(":")[1]) for r in refs)
        dst = tmp / "render.xlsx"
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as w:
            for n in z.namelist():
                b = z.read(n)
                if n == "xl/workbook.xml":
                    s = b.decode("utf-8")
                    s = re.sub(r"<definedNames>.*?</definedNames>|<definedNames\s*/>", "", s, flags=re.S)
                    keep = next((m.group(0) for m in re.finditer(r"<sheet\s[^>]*?/>", s)
                                 if re.search(r'\sname="([^"]*)"', m.group(0)).group(1) == _xml_escape(sheet)), None)
                    if keep is None:
                        return None
                    keep = re.sub(r'\sstate="\w+"', "", keep)
                    s = re.sub(r"<sheets>.*?</sheets>", lambda _: "<sheets>" + keep + "</sheets>"
                               + f'<definedNames><definedName name="_xlnm.Print_Area" localSheetId="0">'
                               + _xml_escape(area) + "</definedName></definedNames>", s, count=1, flags=re.S)
                    s = re.sub(r'\s(activeTab|firstSheet)="\d+"', "", s)
                    b = s.encode("utf-8")
                elif n == part:
                    b = _fit_one_page(b.decode("utf-8")).encode("utf-8")
                elif n == "xl/calcChain.xml":
                    continue
                w.writestr(n, b)
        with tempfile.TemporaryDirectory() as prof:
            run([soffice, f"-env:UserInstallation={Path(prof).as_uri()}", "--headless", "--norestore",
                 "--convert-to", "pdf", "--outdir", str(tmp), str(dst)], timeout=SOFFICE_TIMEOUT, name="LibreOffice 轉檔")
        pdf_path = tmp / "render.pdf"
        if not pdf_path.exists():
            return None
        pdf = pdfium.PdfDocument(str(pdf_path))
        if len(pdf) != len(refs):
            return None
        out = []
        for i in range(len(pdf)):
            im = pdf[i].render(scale=RENDER_DPI / 72).to_pil().convert("RGB")
            bbox = ImageOps.invert(im).getbbox()  # 裁掉頁面空白
            if bbox:
                side = max(bbox[2] - bbox[0], bbox[3] - bbox[1])
                dpi = min(MAX_RENDER_DPI, RENDER_DPI * TARGET_SIDE / max(side, 1))
                if dpi > RENDER_DPI * 1.2:  # 區塊小：提高 DPI 重印（截圖是原解析度嵌入，印大一點才看得清）
                    k = dpi / RENDER_DPI
                    im = pdf[i].render(scale=dpi / 72).to_pil().convert("RGB")
                    bbox = tuple(int(v * k) for v in bbox)
                pad = 20
                im = im.crop((max(0, bbox[0] - pad), max(0, bbox[1] - pad),
                              min(im.width, bbox[2] + pad), min(im.height, bbox[3] + pad)))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            out.append(buf.getvalue())
        pdf.close()
        return out


def _xml_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _fit_one_page(s: str) -> str:
    """工作表設定：縮放成一頁寬一頁高、橫向、A4；移除分頁符號"""
    s = re.sub(r"<rowBreaks\b.*?</rowBreaks>|<colBreaks\b.*?</colBreaks>|<rowBreaks\b[^>]*/>|<colBreaks\b[^>]*/>",
               "", s, flags=re.S)
    s = re.sub(r"<pageSetUpPr\b[^>]*/>", "", s)
    fit = '<pageSetUpPr fitToPage="1"/>'
    if re.search(r"<sheetPr\b[^>]*/>", s):
        s = re.sub(r"<sheetPr\b([^>]*?)\s*/>", lambda m: f"<sheetPr{m.group(1)}>{fit}</sheetPr>", s, count=1)
    elif re.search(r"<sheetPr\b", s):
        # pageSetUpPr 要排在 tabColor、outlinePr 之後
        m = re.search(r"<sheetPr\b[^>]*>(.*?)</sheetPr>", s, re.S)
        inner = m.group(1)
        tail = re.match(r"((?:<tabColor\b[^>]*/>|<outlinePr\b[^>]*/>)*)(.*)", inner, re.S)
        s = s[:m.start(1)] + tail.group(1) + fit + tail.group(2) + s[m.end(1):]
    else:
        s = re.sub(r"(<worksheet\b[^>]*>)", lambda m: m.group(1) + f"<sheetPr>{fit}</sheetPr>", s, count=1)
    s = re.sub(r"<pageSetup\b[^>]*/>", "", s)
    setup = '<pageSetup paperSize="9" orientation="landscape" fitToWidth="1" fitToHeight="1"/>'
    if "<pageMargins" in s:
        s = re.sub(r"(<pageMargins\b[^>]*/>)", lambda m: m.group(1) + setup, s, count=1)
    else:
        s = re.sub(r"(<headerFooter\b|<drawing\b|<legacyDrawing\b|</worksheet>)", lambda m: setup + m.group(1), s, count=1)
    return s
