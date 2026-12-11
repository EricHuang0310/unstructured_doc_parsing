"""
接受 docx 中所有追蹤修訂，輸出定稿版本（等同 Word「接受所有變更」）

docling 透過 python-docx 讀段落，python-docx 的 paragraph.runs 不含 <w:ins> 底下的 run，
導致修訂中新增的文字被漏掉。先在 XML 層接受修訂再交給 docling 即可。

處理規則（ECMA-376 §17.13.5）：
- <w:ins>、<w:moveTo>：拆掉外層標記，保留內容
- <w:del>、<w:moveFrom>：整段移除（含 w:delText）
- 段落標記被刪除（w:pPr/w:rPr/w:del）：與下一段合併
- 表格列被刪除（w:trPr/w:del）：移除整列；被插入（w:trPr/w:ins）：只拿掉標記
- 儲存格被刪除（w:tcPr/w:cellDel）：移除儲存格
- *PrChange（格式修訂）：移除舊格式紀錄，保留目前格式
- 範圍標記（moveFromRangeStart 等）：移除

用法：
  python accept_revisions.py <檔案或資料夾> [...] [-o 輸出資料夾] [--inplace]
  沒有修訂的檔案不會產生輸出（除非指定 -o，會原樣複製，方便後續整批處理）
"""
import argparse
import re
import shutil
import sys
import zipfile
from pathlib import Path

from lxml import etree

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"
NSMAP = {"w": W_NS}

# 需要處理修訂的 XML part
_PART_RE = re.compile(r"^word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$")
_PR_CHANGE = ["rPrChange", "pPrChange", "tblPrChange", "trPrChange", "tcPrChange", "sectPrChange",
              "tblGridChange", "numberingChange"]
_RANGE_MARKS = ["moveFromRangeStart", "moveFromRangeEnd", "moveToRangeStart", "moveToRangeEnd",
                "customXmlInsRangeStart", "customXmlInsRangeEnd", "customXmlDelRangeStart", "customXmlDelRangeEnd"]


def _unwrap(el) -> None:
    """移除元素本身，子節點原位保留"""
    parent = el.getparent()
    idx = parent.index(el)
    for i, child in enumerate(list(el)):
        parent.insert(idx + i, child)
    _drop(el)


def _drop(el) -> None:
    """移除元素；保留其 tail 文字（WordprocessingML 中通常為空白）"""
    parent = el.getparent()
    if el.tail:
        prev = el.getprevious()
        if prev is not None:
            prev.tail = (prev.tail or "") + el.tail
        else:
            parent.text = (parent.text or "") + el.tail
    parent.remove(el)


def _merge_deleted_paragraph_marks(root) -> int:
    """段落標記被刪除時，把下一段的內容接到這一段，並刪除下一段"""
    n = 0
    for p in root.xpath("//w:p[w:pPr/w:rPr/w:del]", namespaces=NSMAP):
        if p.getparent() is None:
            continue
        nxt = p.getnext()
        # 只與同一容器內緊接的段落合併；遇到表格等其他元素則只移除標記
        if nxt is not None and nxt.tag == f"{W}p":
            for child in list(nxt):
                if child.tag != f"{W}pPr":
                    p.append(child)
            nxt.getparent().remove(nxt)
            n += 1
        for mark in p.xpath("./w:pPr/w:rPr/w:del", namespaces=NSMAP):
            mark.getparent().remove(mark)
    return n


def accept_part(xml: bytes) -> tuple[bytes, dict]:
    root = etree.fromstring(xml)
    stats = {}

    def xp(path):
        return root.xpath(path, namespaces=NSMAP)

    # 1) 整列刪除 / 整格刪除
    rows = xp("//w:tr[w:trPr/w:del]")
    for tr in rows:
        tr.getparent().remove(tr)
    cells = xp("//w:tc[w:tcPr/w:cellDel]")
    for tc in cells:
        tc.getparent().remove(tc)
    stats["deleted_rows"], stats["deleted_cells"] = len(rows), len(cells)

    # 2) 被刪除的段落標記 -> 合併段落（需在移除 w:del 內容前處理，避免誤判）
    stats["merged_paragraphs"] = _merge_deleted_paragraph_marks(root)

    # 3) 刪除內容（由內而外，避免父節點先被移除）
    dels = xp("//w:del | //w:moveFrom")
    for el in reversed(dels):
        if el.getparent() is not None:
            _drop(el)
    stats["deletions"] = len(dels)

    # 4) 插入內容：拆標記保留內容；屬性層級的 ins（trPr/w:ins、rPr/w:ins 等空元素）直接移除
    inss = xp("//w:ins | //w:moveTo")
    for el in reversed(inss):
        if el.getparent() is None:
            continue
        if len(el) == 0:
            _drop(el)
        else:
            _unwrap(el)
    stats["insertions"] = len(inss)

    # 5) 格式修訂、儲存格插入/合併標記、範圍標記
    misc = xp("|".join(f"//w:{t}" for t in _PR_CHANGE + _RANGE_MARKS + ["cellIns", "cellMerge"]))
    for el in misc:
        if el.getparent() is not None:
            _drop(el)
    stats["format_changes"] = len(misc)

    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True), stats


def has_revisions(path: Path) -> bool:
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if _PART_RE.match(name):
                data = z.read(name)
                if re.search(rb"<w:(ins|del|moveFrom|moveTo)\b", data):
                    return True
    return False


def accept_file(src: Path, dst: Path) -> dict:
    total: dict = {}
    tmp = dst.with_name(dst.name + ".tmp")
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if _PART_RE.match(item.filename):
                data, stats = accept_part(data)
                for k, v in stats.items():
                    total[k] = total.get(k, 0) + v
            zout.writestr(item, data)
    tmp.replace(dst)
    return total


def main() -> None:
    ap = argparse.ArgumentParser(description="接受 docx 所有追蹤修訂")
    ap.add_argument("inputs", nargs="+", help=".docx 檔案或資料夾")
    ap.add_argument("-o", "--output", help="輸出資料夾")
    ap.add_argument("--inplace", action="store_true", help="直接覆寫原檔（會先備份成 .orig.docx）")
    args = ap.parse_args()
    if not args.output and not args.inplace:
        ap.error("請指定 -o 輸出資料夾或 --inplace")

    files = []
    for raw in args.inputs:
        p = Path(raw)
        files += sorted(p.rglob("*.docx")) if p.is_dir() else [p]
    files = [f for f in files if not f.name.startswith("~$") and not f.name.endswith(".orig.docx")]

    out = Path(args.output) if args.output else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    changed = 0
    for f in files:
        dst = out / f.name if out else f
        if not has_revisions(f):
            if out:
                shutil.copy2(f, dst)
            print(f"-  無修訂      {f.name}")
            continue
        if args.inplace:
            shutil.copy2(f, f.with_name(f.stem + ".orig.docx"))
        stats = accept_file(f, dst)
        changed += 1
        print(f"✓  已接受修訂  {f.name}  {stats}")
    print(f"\n共 {len(files)} 份，{changed} 份含修訂已處理")


if __name__ == "__main__":
    sys.exit(main())
