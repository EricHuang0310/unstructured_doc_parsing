"""
Office 文件內嵌物件（OLE）：Visio 繪圖、內嵌 Word / Excel / PowerPoint / PDF、封裝的檔案

為什麼要處理：Excel 裡看起來像圖片的流程圖，常常其實是嵌入的 Visio 物件（例：G-03-05-003 網行銀客訴_步驟圖.xls
第一個工作表）。LibreOffice 把 .xls 轉 xlsx 時會整個丟掉，openpyxl / Docling 也不讀，結果完全沒有解析。

來源：
  .xls / .doc / .ppt（OLE 複合文件）：根目錄下 MBD… / _… 子儲存區，每個是一個物件
  .xlsx / .docx / .pptx：*/embeddings/ 下的檔案（直接是 docx / xlsx / vsdx，或 oleObject*.bin）
每個物件判斷內容：
  Package 資料流（OOXML 壓縮檔）→ 依內容判斷 .vsdx / .docx / .xlsx / .pptx
  \\x01Ole10Native（「封裝」物件）→ 原始檔名＋內容
  CONTENTS 以 %PDF 開頭 → .pdf
  VisioDocument 資料流 → .vsd（舊版 Visio）
其他（舊版 Word / Excel 物件本身是 OLE 子儲存區、方程式等）→ 不處理，只計數

Visio：程式讀頁面 XML 的圖形文字與連接線（Connect），列出「A → B」，保證正確；LibreOffice 印成圖再交給 Gemma 整理
"""
import io
import re
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path

import olefile
from lxml import etree

VISIO_NS = "http://schemas.microsoft.com/office/visio/2012/main"


@dataclass
class Embedded:
    name: str           # 檔名（封裝物件用原檔名，其他為「內嵌物件N.副檔名」）
    data: bytes
    sheet: str = ""     # 所在工作表（Excel；判斷不出來為空）
    kind: str = ""      # 說明用：Visio 繪圖 / Word 文件 …


KIND = {".vsdx": "Visio 繪圖", ".vsd": "Visio 繪圖", ".docx": "Word 文件", ".xlsx": "Excel 活頁簿",
        ".pptx": "PowerPoint 簡報", ".pdf": "PDF"}


def _package_ext(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
    except zipfile.BadZipFile:
        return ""
    for prefix, ext in (("visio/", ".vsdx"), ("word/", ".docx"), ("xl/", ".xlsx"), ("ppt/", ".pptx")):
        if any(n.startswith(prefix) for n in names):
            return ext
    return ""


def _ole10native(data: bytes) -> tuple[str, bytes] | None:
    """「封裝」物件：size(4) flags(2) label\\0 path\\0 reserved(4) tmp_len(4) tmp\\0 size(4) data"""
    try:
        i = 6
        label_end = data.index(b"\0", i)
        label = data[i:label_end].decode("cp950", "replace")
        i = data.index(b"\0", label_end + 1) + 1 + 4
        n = struct.unpack_from("<I", data, i)[0]
        i += 4 + n
        size = struct.unpack_from("<I", data, i)[0]
        return Path(label.replace("\\", "/")).name or "封裝物件", data[i + 4:i + 4 + size]
    except (ValueError, struct.error):
        return None


def _from_ole(ole: olefile.OleFileIO, prefix: list[str], n: int) -> Embedded | None:
    def has(name):
        return ole.exists("/".join(prefix + [name]))

    def read(name):
        return ole.openstream(prefix + [name]).read()

    if has("Package"):
        data = read("Package")
        ext = _package_ext(data)
        return Embedded(f"內嵌物件{n}{ext}", data, kind=KIND.get(ext, "")) if ext else None
    if has("\x01Ole10Native"):
        got = _ole10native(read("\x01Ole10Native"))
        if got:
            return Embedded(got[0], got[1], kind="封裝檔案")
    if has("CONTENTS"):
        data = read("CONTENTS")
        if data[:5] == b"%PDF-":
            return Embedded(f"內嵌物件{n}.pdf", data, kind="PDF")
    if has("VisioDocument"):
        return Embedded(f"內嵌物件{n}.vsd", read("VisioDocument"), kind="Visio 繪圖")
    return None


def _from_bin(data: bytes, n: int) -> Embedded | None:
    """oleObject*.bin（本身是 OLE 複合文件）"""
    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
    except OSError:
        return None
    with ole:
        return _from_ole(ole, [], n)


# ---------------------------------------------------------------- 各格式

def _xls_sheet_of(ole: olefile.OleFileIO) -> dict[int, str]:
    """.xls：物件儲存區 MBDxxxxxxxx 的編號出現在哪個工作表的子資料流 → {編號: 工作表名稱}
    BoundSheet8 記錄（0x0085）給每個工作表子資料流的起點"""
    try:
        wb = ole.openstream("Workbook").read()
    except OSError:
        return {}
    i, sheets = 0, []
    while i + 4 <= len(wb):
        typ, ln = struct.unpack_from("<HH", wb, i)
        if typ == 0x0085 and ln >= 8:
            pos, n, flag = struct.unpack_from("<I", wb, i + 4)[0], wb[i + 10], wb[i + 11]
            raw = wb[i + 12:i + 12 + n * (2 if flag & 1 else 1)]
            sheets.append((pos, raw.decode("utf-16-le" if flag & 1 else "cp950", "replace")))
        elif typ == 0x000A and sheets:  # 全域區結束
            break
        i += 4 + ln
    sheets.sort()
    out = {}
    for entry in ole.listdir(streams=False, storages=True):
        if len(entry) == 1 and re.fullmatch(r"MBD[0-9A-Fa-f]{8}", entry[0]):
            key = struct.pack("<I", int(entry[0][3:], 16))
            for k, (pos, name) in enumerate(sheets):
                end = sheets[k + 1][0] if k + 1 < len(sheets) else len(wb)
                if wb.find(key, pos, end) >= 0:
                    out[int(entry[0][3:], 16)] = name
                    break
    return out


def _from_ole_file(path: Path) -> list[Embedded]:
    out = []
    with olefile.OleFileIO(str(path)) as ole:
        where = _xls_sheet_of(ole) if path.suffix.lower() == ".xls" else {}
        storages = sorted({e[0] for e in ole.listdir(streams=False, storages=True)
                           if len(e) == 1 and re.fullmatch(r"(MBD[0-9A-Fa-f]{8}|_\d+|ObjectPool)", e[0])})
        for st in storages:
            subs = [[st]] if st != "ObjectPool" else [[st, e[1]] for e in ole.listdir(streams=False, storages=True)
                                                       if len(e) == 2 and e[0] == st]
            for prefix in subs:
                emb = _from_ole(ole, prefix, len(out) + 1)
                if emb:
                    m = re.fullmatch(r"MBD([0-9A-Fa-f]{8})", prefix[-1])
                    emb.sheet = where.get(int(m.group(1), 16), "") if m else ""
                    out.append(emb)
    return out


def _from_zip(path: Path) -> list[Embedded]:
    out = []
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        owner = {}  # 內嵌檔 → 工作表名稱（xlsx：工作表的 rels 指向 embeddings）
        if "xl/workbook.xml" in names:
            from parsing.excel_drawings import _rels, sheet_paths
            for sheet, part in sheet_paths(z).items():
                for target in _rels(z, part).values():
                    if "/embeddings/" in target:
                        owner[target] = sheet
        for n in sorted(x for x in names if re.match(r"(xl|word|ppt)/embeddings/[^/]+$", x)):
            data = z.read(n)
            ext = Path(n).suffix.lower()
            if ext == ".bin":
                emb = _from_bin(data, len(out) + 1)
            elif ext in (".docx", ".xlsx", ".pptx", ".vsdx", ".pdf", ".docm", ".xlsm", ".pptm"):
                ext = {".docm": ".docx", ".xlsm": ".xlsx", ".pptm": ".pptx"}.get(ext, ext)
                emb = Embedded(f"內嵌物件{len(out) + 1}{ext}", data, kind=KIND.get(ext, ""))
            else:
                emb = None
            if emb:
                emb.sheet = owner.get(n, "")
                out.append(emb)
    return out


def extract(path: Path) -> list[Embedded]:
    """回傳文件中可處理的內嵌物件；讀取失敗回空清單（不影響主文件解析）"""
    try:
        if olefile.isOleFile(str(path)):
            return _from_ole_file(path)
        if zipfile.is_zipfile(path):
            return _from_zip(path)
    except Exception:  # noqa: BLE001
        return []
    return []


# ---------------------------------------------------------------- Visio

def _visio_text(shape) -> str:
    t = shape.find(f"{{{VISIO_NS}}}Text")
    return re.sub(r"\s+", " ", "".join(t.itertext())).strip() if t is not None else ""


def visio_pages(vsdx: bytes) -> list[dict]:
    """.vsdx 每頁 → {"name", "texts": [圖形文字], "edges": ["A → B", "A →（Y）B"]}
    連接線（Connect）兩端黏著的圖形 = 起點與終點；連接線本身的文字（Y / N）是分支條件。
    起點或終點沒有文字、或接回自己的，略過（交給看圖的模型）"""
    out = []
    with zipfile.ZipFile(io.BytesIO(vsdx)) as z:
        names = z.namelist()
        page_names = {}
        if "visio/pages/pages.xml" in names:
            rels = {}
            rel = "visio/pages/_rels/pages.xml.rels"
            if rel in names:
                for r in etree.fromstring(z.read(rel)):
                    rels[r.get("Id")] = "visio/pages/" + r.get("Target", "")
            for p in etree.fromstring(z.read("visio/pages/pages.xml")).iter(f"{{{VISIO_NS}}}Page"):
                rid = next((v for k, v in p.find(f"{{{VISIO_NS}}}Rel").attrib.items() if k.endswith("}id")), None) \
                    if p.find(f"{{{VISIO_NS}}}Rel") is not None else None
                if rid in rels:
                    page_names[rels[rid]] = p.get("NameU") or p.get("Name") or ""
        pages = sorted((n for n in names if re.match(r"visio/pages/page\d+\.xml$", n)),
                       key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
        for n in pages:
            root = etree.fromstring(z.read(n))
            text = {sh.get("ID"): _visio_text(sh) for sh in root.iter(f"{{{VISIO_NS}}}Shape")}
            ends: dict[str, dict[str, str]] = {}
            for c in root.iter(f"{{{VISIO_NS}}}Connect"):
                ends.setdefault(c.get("FromSheet"), {})[c.get("FromCell")] = c.get("ToSheet")
            edges = []
            for conn, e in ends.items():
                a, b = text.get(e.get("BeginX", "")), text.get(e.get("EndX", ""))
                if not a or not b or e.get("BeginX") == e.get("EndX"):
                    continue
                label = text.get(conn, "")
                edges.append((a, label, b))
            texts = [t for sid, t in text.items() if t and sid not in ends]
            out.append({"name": page_names.get(n, ""), "texts": texts,
                        "edges": [f"{a} →{'（' + lab + '）' if lab else ' '}{b}" for a, lab, b in _flow_order(edges)]})
    return out


def _flow_order(edges: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """依流程先後排列：從沒有箭頭指入的節點（開始）出發廣度優先；剩下的（迴圈等）照原順序接在後面"""
    incoming = {b for _, _, b in edges}
    starts = [a for a, _, _ in edges if a not in incoming]
    starts.sort(key=lambda n: 0 if re.match(r"(開始|起始|start|begin)", n, re.I) else 1)  # 「開始」優先
    seen_nodes, ordered, used = set(), [], set()
    for start in dict.fromkeys(starts):  # 每個起點走完再換下一個
        queue = [start]
        while queue:
            node = queue.pop(0)
            if node in seen_nodes:
                continue
            seen_nodes.add(node)
            for i, (a, lab, b) in enumerate(edges):
                if a == node and i not in used:
                    used.add(i)
                    ordered.append((a, lab, b))
                    queue.append(b)
    return ordered + [e for i, e in enumerate(edges) if i not in used]


def describe_visio(emb: Embedded, work: Path, soffice: str, run, dpi: int = 200, max_side: int = 4000) -> list[str]:
    """Visio → 每頁一段 Markdown：程式讀出的流程（保證正確）＋ LibreOffice 印成圖後 Gemma 的描述"""
    import pypdfium2 as pdfium

    from inference.vlm_pictures import describe_drawing

    pages = visio_pages(emb.data) if emb.name.endswith(".vsdx") else []
    src = work / f"visio_{abs(hash(emb.data)) % 10**8}{Path(emb.name).suffix}"
    src.write_bytes(emb.data)
    import tempfile
    with tempfile.TemporaryDirectory() as prof:
        run([soffice, f"-env:UserInstallation={Path(prof).as_uri()}", "--headless", "--norestore",
             "--convert-to", "pdf", "--outdir", str(work), str(src)], timeout=300, name="LibreOffice 轉檔")
    pdf_path = src.with_suffix(".pdf")
    pdf = pdfium.PdfDocument(str(pdf_path)) if pdf_path.exists() else None
    n = max(len(pages), len(pdf) if pdf else 0)
    out = []
    for i in range(n):
        info = pages[i] if i < len(pages) else {"name": "", "texts": [], "edges": []}
        head = f"### 內嵌 Visio 繪圖「{emb.name}」" + (f"第 {i + 1} 頁" if n > 1 else "") + (f"（{info['name']}）" if info["name"] else "")
        parts = [head]
        if info["edges"]:
            parts.append("流程（程式從 Visio 連接線讀出）：\n" + "\n".join(f"- {e}" for e in info["edges"]))
        if pdf and i < len(pdf):
            w, h = pdf[i].get_size()
            scale = min(dpi / 72, max_side / max(w, h))
            buf = io.BytesIO()
            pdf[i].render(scale=scale).to_pil().convert("RGB").save(buf, format="PNG")
            try:
                parts.append(describe_drawing(buf.getvalue(), f"{src.stem}_{i + 1}.png", info["texts"], info["edges"]))
            except Exception as e:  # noqa: BLE001
                parts.append(f"（圖形描述失敗：{type(e).__name__}）" + ("\n" + "\n".join(f"- {t}" for t in info["texts"]) if info["texts"] else ""))
        elif info["texts"]:
            parts.append("（無法轉成圖片，以下為圖形文字）\n" + "\n".join(f"- {t}" for t in info["texts"]))
        out.append("\n\n".join(parts))
    if pdf:
        pdf.close()
    return out
