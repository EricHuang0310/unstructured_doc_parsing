"""
表單型 Word：依版面座標重組文字方塊與段落（pipeline.parse_word 判斷為表單型時使用）

對象：PDF 轉成的 Word 表單（Acrobat 匯出等）—— 大量依「頁面」定位的浮動圖形（格線、方框）＋文字方塊。
      例：19-1101108.docx（股務 457 申請書：824 個浮動圖形、20 個文字方塊，文字 41% 在文字方塊內）。
問題：Docling 依 XML 順序讀，文字方塊與段落交錯，欄位名稱被打散（「佰 / 拾 / 億」一字一行）；
      LibreOffice 轉 PDF 一頁要 4–6 分鐘（文字方塊裡的表格），轉圖給 VLM 不可行。
判斷（is_form）：依頁面定位的物件 ≥ 50、文字方塊 ≥ 5、文字方塊內文字 ≥ 三成。
      港股委託限價.docx（429 個浮動物件，但文字幾乎都在一般段落，是 PDF 轉成的規章）不算：那種 Docling 較好（保留自動編號）。

做法：
  1. 文字方塊：讀 wp:anchor 的頁面座標（positionH / V posOffset，相對 page；margin / column 加頁邊界）
  2. 一般段落：本身沒有座標 —— 用「掛在這個段落上的浮動圖形」上緣中位數推估；沒掛圖形的沿用前一段，整體不遞減
  3. 直排標籤（一字一段，「請 / 股 / 東 / 務 / 必…」）依文件順序併回一個詞（先用原始座標判斷，再推估）
  4. 段落維持文件順序；文字方塊依 (頁, y, x) 分列（上緣相近的同一列以「　」分隔），插在推估位置比它低的第一個段落之前
  5. 表格（一般與文字方塊內）→ Markdown 表格；Wingdings 字型的私用區字元 → □ ① 等
  6. 分頁只認分頁符號（PDF 轉檔的分節多半仍在同一頁）
convert() 另算涵蓋率（原檔每個字是否出現在輸出），太低時呼叫端退回 Docling。
"""
import re
import statistics
import zipfile
from dataclasses import dataclass
from pathlib import Path

from lxml import etree

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {
    "w": W,
    "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
    "wps": "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
}
EMU_CM = 360000
TWIP_EMU = 635
ROW_TOL = 0.18 * EMU_CM          # 上緣相差在此範圍內視為同一列
SYM = {"F06E": "■", "F0A8": "□", "F06F": "□", "F0FE": "☑", "F0FD": "☒", "F0A1": "○", "F06C": "●"}
# Wingdings 的字在 w:t 裡是私用區字元（U+F0xx）：只在確定字型是 Wingdings 時轉換
#（Big5 造字也轉到私用區 U+E000–F848，不能一律對應）
WINGDINGS = {**{0xF080 + i: "⓪①②③④⑤⑥⑦⑧⑨⑩"[i] for i in range(11)}, 0xF0A8: "□", 0xF06F: "□", 0xF071: "□",
             0xF06E: "■", 0xF0FE: "☑", 0xF0FD: "☒", 0xF0FB: "☒", 0xF0A1: "○", 0xF06C: "●", 0xF09F: "•",
             0xF0D8: "➢", 0xF0E0: "→", 0xF0E8: "➔", 0xF0FC: "✓", 0xF0A7: "▪"}
SKIP = {"AlternateContent", "drawing", "pict", "txbxContent", "Fallback"}


@dataclass
class Item:
    page: int
    x: float
    y: float
    w: float
    h: float
    text: str = ""
    table: str = ""          # Markdown 表格（文字方塊內）
    kind: str = "p"          # p（段落）/ box（文字方塊）
    exact: bool = True       # 座標是否精確（段落是推估）


def _q(el) -> str:
    return etree.QName(el).localname


def _text(el) -> str:
    """段落 / 儲存格文字：w:t、w:tab、w:br、w:sym（勾選框等符號字型）；不含浮動物件裡的文字"""
    out = []

    def walk(node):
        for ch in node:
            name = _q(ch)
            if name in SKIP:
                continue
            if name == "t":
                txt = ch.text or ""
                fonts = ch.getparent().find("w:rPr/w:rFonts", NS) if _q(ch.getparent()) == "r" else None
                if fonts is not None and "wingdings" in (fonts.get(f"{{{W}}}ascii") or "").lower():
                    txt = "".join(WINGDINGS.get(ord(c), c) for c in txt)
                out.append(txt)
            elif name == "tab":
                out.append(" ")
            elif name in ("br", "cr"):
                out.append(" ")
            elif name == "sym":
                out.append(SYM.get((ch.get(f"{{{W}}}char") or "").upper(), "□"))
            else:
                walk(ch)

    walk(el)
    return re.sub(r"[ \t　]+", " ", "".join(out)).strip()


def _table_md(tbl) -> str:
    from parsing.tidy import clean_table
    rows = []
    for tr in tbl.findall("w:tr", NS):
        row = []
        for tc in tr.findall("w:tc", NS):
            span = tc.find("w:tcPr/w:gridSpan", NS)
            vm = tc.find("w:tcPr/w:vMerge", NS)
            cont = vm is not None and vm.get(f"{{{W}}}val") in (None, "continue")
            txt = "" if cont else " ".join(t for t in (_text(p) for p in tc.iter(f"{{{W}}}p")) if t)
            row.append(txt.replace("|", "\\|"))
            row += [""] * (int(span.get(f"{{{W}}}val")) - 1 if span is not None else 0)
        if any(c for c in row):
            rows.append(row)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width] + ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(clean_table(lines))


def _anchor_pos(anchor, margins) -> tuple[float, float, float, float] | None:
    def axis(d):
        pos = anchor.find(f"wp:position{d}", NS)
        if pos is None:
            return None
        off = pos.find("wp:posOffset", NS)
        if off is None:
            return None
        rel = pos.get("relativeFrom")
        base = 0
        if rel in ("margin", "column", "insideMargin", "leftMargin", "topMargin"):
            base = margins[0 if d == "H" else 1]
        elif rel not in ("page",):
            return None  # paragraph / line / character：要排版才知道
        return base + int(off.text)

    x, y = axis("H"), axis("V")
    if x is None or y is None:
        return None
    ext = anchor.find("wp:extent", NS)
    return x, y, int(ext.get("cx", 0)), int(ext.get("cy", 0))


def _anchors(el):
    """段落裡的浮動物件（mc:Choice 內或直接的 w:drawing）；跳過 mc:Fallback（VML 重複一份）"""
    for a in el.iter(f"{{{NS['wp']}}}anchor"):
        anc, fallback = a.getparent(), False
        while anc is not None and anc is not el:
            if _q(anc) == "Fallback":
                fallback = True
                break
            anc = anc.getparent()
        if not fallback:
            yield a


def stats(docx: Path) -> dict:
    """依頁面定位的浮動物件數、文字方塊數、文字方塊內文字佔全文的比例"""
    x = zipfile.ZipFile(docx).read("word/document.xml").decode("utf-8", "replace")
    x = re.sub(r"<mc:Fallback>.*?</mc:Fallback>", "", x, flags=re.S)  # VML 重複一份，不算
    def chars(s):
        return len(re.sub(r"\s", "", "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", s))))
    total = chars(x)
    in_box = sum(chars(m) for m in re.findall(r"<w:txbxContent>.*?</w:txbxContent>", x, flags=re.S))
    return {"page_anchors": len(re.findall(r'<wp:positionV relativeFrom="page"', x)),
            "text_boxes": x.count("<wps:txbx"), "chars": total, "box_ratio": round(in_box / total, 2) if total else 0}


def is_form(docx: Path) -> bool:
    """表單型：大量依頁面定位的物件，且文字方塊裡的文字至少三成
    （港股委託限價.docx 也有 429 個浮動物件，但 3.9 萬字幾乎都在一般段落，是 PDF 轉成的規章；那種 Docling 較好，保留自動編號）"""
    s = stats(docx)
    return s["page_anchors"] >= 50 and s["text_boxes"] >= 5 and s["box_ratio"] >= 0.3


def extract(docx: Path) -> list[Item]:
    """回傳文件順序的項目：段落 / 表格（kind=p，座標為推估）與文字方塊（kind=box，座標精確）"""
    root = etree.fromstring(zipfile.ZipFile(docx).read("word/document.xml"))
    body = root.find("w:body", NS)
    m = body.find("w:sectPr/w:pgMar", NS)
    margins = ((int(m.get(f"{{{W}}}left", 1440)) * TWIP_EMU, int(m.get(f"{{{W}}}top", 1440)) * TWIP_EMU)
               if m is not None else (1440 * TWIP_EMU, 1440 * TWIP_EMU))
    items: list[Item] = []
    page = 1
    for blk in body:
        name = _q(blk)
        if name not in ("p", "tbl"):
            continue
        positions = []
        for a in _anchors(blk):
            pos = _anchor_pos(a, margins)
            if pos is None:
                continue
            tb = a.find(".//wps:txbx/w:txbxContent", NS)
            if tb is None:
                positions.append(pos)
                continue
            texts, tables = [], []
            for ch in tb:
                if _q(ch) == "p" and _text(ch):
                    texts.append(_text(ch))
                elif _q(ch) == "tbl" and _table_md(ch):
                    tables.append(_table_md(ch))
            if texts or tables:
                items.append(Item(page, pos[0], pos[1], pos[2], pos[3], " ".join(texts), "\n\n".join(tables), "box"))
        text = _text(blk) if name == "p" else ""
        table = _table_md(blk) if name == "tbl" else ""
        if text or table:
            y = statistics.median(p[1] for p in positions) if positions else None
            items.append(Item(page, min(p[0] for p in positions) if positions else 0, y if y is not None else -1,
                              0, 0, text, table, "p", exact=y is not None))
        if blk.find(".//w:br[@w:type='page']", NS) is not None:
            page += 1
    return items


def _flow_y(flow: list[Item]) -> None:
    """段落推估座標：沒掛圖形的沿用前一段；整體不遞減（文件順序就是閱讀順序）"""
    last = 0.0
    for it in flow:
        if it.y < 0:
            it.y = last
        it.y = max(it.y, last)
        last = it.y


SYMBOLS = set("□■○●☑☒•▪➢→➔✓")


def _merge_single_chars(flow: list[Item]) -> list[Item]:
    """直排標籤（一字一段：「請 / 股 / 東 / 務 / 必…」）依文件順序併回一個詞。
    相鄰兩個 1–2 字段落：座標都精確時，下一字要在下方 0–1.3 cm 內（直排每字約 0.4–0.5 cm，「認 / 證 / 欄」間距 1.15 cm）；
    任一方座標為推估時直接併。單獨的符號（□ 等）不併。
    不能用 x 判斷：段落的 x 是掛在上面的格線左端，與字的位置無關"""
    def short(it):
        t = it.text.replace(" ", "")
        return not it.table and 0 < len(t) <= 2 and not set(t) <= SYMBOLS

    out: list[Item] = []
    for it in flow:
        prev = out[-1] if out else None
        if short(it) and prev is not None and prev.kind == "short":
            dy = it.y - prev.y
            if not (it.exact and prev.exact) or 0 < dy < 1.3 * EMU_CM:
                prev.text += it.text.replace(" ", "")
                prev.y = it.y if it.exact else prev.y  # 用最後一字的位置比較下一字
                prev.exact = prev.exact or it.exact
                continue
        if short(it):
            it = Item(it.page, it.x, it.y, 0, 0, it.text.replace(" ", ""), "", "short", it.exact)
        out.append(it)
    for it in out:
        if it.kind == "short":
            it.kind = "p"
    return out


def _box_rows(boxes: list[Item]) -> list[tuple[int, float, str]]:
    """文字方塊依 (頁, y, x) 排序，上緣相近的併成一列 → [(頁, y, 文字或表格)]"""
    rows, cur = [], []

    def flush():
        if cur:
            texts = [b.text for b in sorted(cur, key=lambda b: b.x) if b.text]
            if texts:
                rows.append((cur[0].page, cur[0].y, "　".join(texts)))
            cur.clear()

    for b in sorted(boxes, key=lambda b: (b.page, b.y, b.x)):
        if b.table:
            flush()
            rows.append((b.page, b.y, ((b.text + "\n\n") if b.text else "") + b.table))
            continue
        if cur and (b.page != cur[0].page or abs(b.y - cur[0].y) > ROW_TOL):
            flush()
        cur.append(b)
    flush()
    return rows


def to_markdown(items: list[Item]) -> str:
    flow = _merge_single_chars([i for i in items if i.kind == "p"])  # 先用原始座標併直排字
    _flow_y(flow)
    rows = _box_rows([i for i in items if i.kind == "box"])
    out, ri = [], 0
    for it in flow:  # 文字方塊列插在推估位置比它低的第一個段落之前
        while ri < len(rows) and (rows[ri][0], rows[ri][1]) < (it.page, it.y):
            out.append(rows[ri][2])
            ri += 1
        out.append(it.table or it.text)
    out += [r[2] for r in rows[ri:]]
    md = "\n".join(("\n" + o + "\n") if o.startswith("|") or "\n|" in o else o for o in out)
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def pictures(docx: Path, min_side: int = 64) -> list[tuple[str, bytes]]:
    """文件中的圖片（依出現順序、去重；跳過 VML Fallback 重複、EMF / WMF 等 PIL 打不開的格式與小圖示）→ [(名稱, PNG)]
    表單路線不跑 Docling（19-1101108.docx 的 824 個浮動圖形讓 Docling 要 2 分多鐘），圖片直接從這裡取"""
    import hashlib
    import io

    from PIL import Image
    z = zipfile.ZipFile(docx)
    root = etree.fromstring(z.read("word/document.xml"))
    rels = {}
    if "word/_rels/document.xml.rels" in z.namelist():
        for r in etree.fromstring(z.read("word/_rels/document.xml.rels")):
            if r.get("TargetMode") != "External":
                rels[r.get("Id")] = "word/" + r.get("Target", "").lstrip("/").removeprefix("word/")
    out, seen = [], set()
    rid_attr = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
    for blip in root.iter(f"{{{NS['a']}}}blip"):
        anc, fallback = blip.getparent(), False
        while anc is not None:
            if _q(anc) == "Fallback":
                fallback = True
                break
            anc = anc.getparent()
        target = rels.get(blip.get(rid_attr, ""))
        if fallback or not target or target not in z.namelist():
            continue
        data = z.read(target)
        h = hashlib.md5(data).hexdigest()
        if h in seen:
            continue
        seen.add(h)
        try:
            im = Image.open(io.BytesIO(data)).convert("RGB")
        except Exception:  # noqa: BLE001
            continue
        if min(im.size) < min_side:
            continue
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        out.append((Path(target).name, buf.getvalue()))
    return out


def coverage(docx: Path, md: str) -> float:
    """原檔文字（不含 VML 重複的 Fallback、私用區字元）在輸出中出現的比例（依字元計數）"""
    from collections import Counter
    x = zipfile.ZipFile(docx).read("word/document.xml").decode("utf-8", "replace")
    x = re.sub(r"<mc:Fallback>.*?</mc:Fallback>", "", x, flags=re.S)
    src = Counter(c for c in "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", x))
                  if not c.isspace() and not 0xE000 <= ord(c) <= 0xF8FF)
    if not src:
        return 1.0
    got = Counter(c for c in md if not c.isspace())
    return sum(min(n, got[c]) for c, n in src.items()) / sum(src.values())


def convert(docx: Path) -> tuple[str, dict]:
    """表單重組 → (Markdown, 資訊 {text_boxes, box_ratio, coverage})"""
    s = stats(docx)
    md = to_markdown(extract(docx))
    return md, {"text_boxes": s["text_boxes"], "box_ratio": s["box_ratio"], "coverage": round(coverage(docx, md), 3)}


if __name__ == "__main__":
    import sys
    for f in sys.argv[1:]:
        p = Path(f)
        print(f"===== {p.name} {stats(p)} 表單型={is_form(p)}")
        print(to_markdown(extract(p)))
