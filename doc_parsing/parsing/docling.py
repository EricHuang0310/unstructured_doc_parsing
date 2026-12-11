"""Docling 包裝：轉換器（只載一次、加鎖）、複雜表格偵測、誤標為頁首頁尾的正文"""
import os
import re
import threading
from pathlib import Path

from quality.text import DOT_LEADER, PAGE_NO, norm


ARTIFACTS = Path(__file__).resolve().parents[1] / ".venv" / "docling_models"
# 有本地模型（公司內網，防火牆擋 HF 下載）→ 離線從本地讀；沒有（demo 機）→ 讓 Docling 連網下載到 HF 快取
LOCAL_MODELS = ARTIFACTS.is_dir()
if LOCAL_MODELS:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")

_docling_lock = threading.Lock()
_converter = None


def converter():
    global _converter
    if _converter is None:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption
        opts = PdfPipelineOptions(artifacts_path=ARTIFACTS if LOCAL_MODELS else None, do_ocr=False, generate_picture_images=True, images_scale=2.0)
        _converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})
    return _converter


def docling_convert(path: Path):
    with _docling_lock:
        doc = converter().convert(path).document
    fix_reading_order(doc)
    return doc


def fix_reading_order(doc) -> int:
    """Docling 閱讀順序把頁面最上方的內容排到該頁最後 → 移回該頁最前面。回傳移動的數量。
    實例：R07 人工智慧系統公平性及人為監督管理辦法
      第 1 頁：置中大標「台新國際商業銀行／人工智慧系統…管理辦法」輸出在「三、名詞定義」之後（2026-11-27）
      第 2 頁：最上方的「(七) 人在迴圈上…」（接續上一頁的清單）和頁尾的「(二)「資料蒐集及輸入」階段」
              被歸成同一個清單群組，排到這頁最後（2026-11-27）
    條件：位置比同一頁排在它前面（且沒被移動）的所有內容都高（2pt 以上），而且
      - 單欄頁面（同一高度沒有左右並排的內容）：任何項目都可以移
      - 多欄頁面：只移橫跨頁面水平中線的標題（置中的大標），避免把右欄內容搬到左欄前面
    移動方式：從原本的群組（例如清單）拿出來，放在該頁第一個內容之前"""
    from docling_core.types.doc import ContentLayer, DocItemLabel, GroupItem, RefItem

    rows = {}   # 頁碼 → [(item, 上, 下, 左, 右)]，依閱讀順序
    for it, _ in doc.iterate_items(with_groups=False):
        pv = (getattr(it, "prov", None) or [None])[0]
        if pv is None or pv.page_no not in doc.pages or getattr(it, "content_layer", None) == ContentLayer.FURNITURE:
            continue
        b = pv.bbox.to_top_left_origin(doc.pages[pv.page_no].size.height)
        rows.setdefault(pv.page_no, []).append((it, b.t, b.b, b.l, b.r))

    def side_by_side(a, b) -> bool:
        overlap = min(a[2], b[2]) - max(a[1], b[1])
        return overlap > 0.5 * min(a[2] - a[1], b[2] - b[1]) and (a[4] <= b[3] or b[4] <= a[3])

    def movable(it) -> bool:   # 直接掛在本文或群組（清單等）下；表格、圖片裡的文字不動
        par = it.parent.resolve(doc) if it.parent else None
        return par is not None and (par is doc.body or isinstance(par, GroupItem))

    moved = 0
    for pg, rs in rows.items():
        single = not any(side_by_side(a, b) for i, a in enumerate(rs) for b in rs[i + 1:])
        w = doc.pages[pg].size.width
        kept, move = [], []
        for r in rs:
            it, top, _, l, rgt = r
            heading = getattr(it, "label", None) in (DocItemLabel.TITLE, DocItemLabel.SECTION_HEADER) and l < w / 2 < rgt
            if kept and top < min(k[1] for k in kept) - 2 and (single or heading) and movable(it):
                move.append(r)
            else:
                kept.append(r)
        if not move:
            continue
        # 移動的項目之間依實際位置由上到下（Docling 給的相對順序也可能是錯的：證券操作說明第 2 頁
        # 「備註：開戶完成時間…」在 A、B 兩行上面，原本排在它們後面）
        move = [r[0] for r in sorted(move, key=lambda r: (round(r[1]), r[3]))]
        # 插入位置：該頁第一個留下的內容。它的最上層祖先（本文的直接子項）若從這頁才開始，插在祖先之前；
        # 若祖先從前一頁就開始（跨頁的清單），插在同一個群組裡、它的前面
        anchor = kept[0][0]
        top_anc = anchor
        while top_anc.parent and top_anc.parent.resolve(doc) is not doc.body:
            top_anc = top_anc.parent.resolve(doc)
        anc_first = next(iter(rows_of(top_anc, doc)), pg)
        if anc_first == pg:
            parent, before = doc.body, top_anc
        else:
            parent, before = anchor.parent.resolve(doc), anchor
        for it in move:
            old = it.parent.resolve(doc)
            old.children[:] = [c for c in old.children if c.cref != it.self_ref]
            idx = next(i for i, c in enumerate(parent.children) if c.cref == before.self_ref)
            parent.children.insert(idx, RefItem(cref=it.self_ref))
            it.parent = RefItem(cref=parent.self_ref)
            moved += 1
    return moved


def rows_of(node, doc):
    """節點（含子孫）各框所在的頁碼，依順序"""
    for pv in getattr(node, "prov", None) or []:
        yield pv.page_no
    for ch in getattr(node, "children", None) or []:
        yield from rows_of(ch.resolve(doc), doc)


fix_heading_order = fix_reading_order   # 舊名稱


def complex_table_pages(doc) -> dict[int, int]:
    """Docling 解析結果中含合併儲存格（row_span / col_span > 1）的表格 → {頁碼: 張數}
    實測：機場停車權益表（各卡別對應不同門檻與天數）Docling 把 15 種卡別擠成一格；沒有合併儲存格的表格則大致正確"""
    out: dict[int, int] = {}
    for t in doc.tables:
        if not t.prov:
            continue
        if any((c.row_span or 1) > 1 or (c.col_span or 1) > 1 for c in t.data.table_cells):
            pg = t.prov[0].page_no
            out[pg] = out.get(pg, 0) + 1
    return out


def misplaced_furniture(doc, page_texts: list[str] | None = None) -> dict[int, tuple[list[str], list[str]]]:
    """Docling 有時把頁面最上 / 最下的正文標成頁首 / 頁尾（例如接續上一頁的句子「日期，並列印簽呈裝訂於…備查。」），
    頁首頁尾不輸出時這行會跟著不見。多頁文件中，文字（去掉數字後）只出現在一頁、又不是頁碼的頁首 / 頁尾 → 視為正文救回。
    page_texts（每頁文字層）：Docling 只在某一頁把章節頁尾標成頁尾、其他頁標法不同時，用文字層再確認一次——出現在兩頁以上的就是真的頁首頁尾。
    回傳 {頁碼: (要放在頁首的行, 要放在頁尾的行)}"""
    from collections import Counter

    from docling_core.types.doc import ContentLayer, DocItemLabel
    if len(doc.pages) < 2:
        return {}
    items = []
    for it, _ in doc.iterate_items(with_groups=False, included_content_layers={ContentLayer.FURNITURE}):
        if it.label in (DocItemLabel.PAGE_HEADER, DocItemLabel.PAGE_FOOTER) and getattr(it, "text", "").strip() and it.prov:
            items.append((it.prov[0].page_no, it.label, it.text.strip()))
    key = lambda t: re.sub(r"\d+", "", norm(t))
    pages_of = Counter()
    for k in {(pg, key(t)) for pg, _, t in items}:
        pages_of[k[1]] += 1
    # 目錄行（「第一章 通則……1」）不算：去掉點線與數字後會跟正文小標一模一樣，讓小標被誤當成重複的頁首（2026-11-20）
    norm_pages = [[re.sub(r"\d+", "", norm(ln)) for ln in re.split(r"[\r\n]+", t) if ln.strip() and not DOT_LEADER.search(ln)]
                  for t in page_texts or []]
    out: dict[int, tuple[list[str], list[str]]] = {}
    for pg, label, t in items:
        k = key(t)
        if pages_of[k] > 1 or len(k) < 4 or PAGE_NO.search(t):
            continue
        if page_texts and sum(any(k in ln and len(k) * 2 >= len(ln) for ln in pt) for pt in norm_pages) > 1:
            continue   # 文字層有兩頁以上的「一行」主要就是這段文字（不算正文句子裡剛好含有）
        out.setdefault(pg, ([], []))[0 if label == DocItemLabel.PAGE_HEADER else 1].append(t)
    return out


_generic_lock = threading.Lock()
_any_converter = None


def docling_any(path: Path):
    """Word、Excel、網頁、文字等用 Docling 預設設定（allowed_formats 全開）；轉換器共用，不每次重建"""
    global _any_converter
    with _generic_lock:
        if _any_converter is None:
            from docling.document_converter import DocumentConverter
            _any_converter = DocumentConverter()
        return _any_converter.convert(path).document


def table_continuations(doc) -> dict[int, dict]:
    """跨頁表格：上一頁最後一個正文項目是表格的頁 → {"header", "label", "cols", "first_table"}
    header：上一頁那張表格的表頭（它本身是延續的，就沿用更前面的表頭）；label：最後一列的第一欄（空白就往上找）；
    first_table：這頁第一個項目是欄數相同、第一列像延續（第一欄空白，或與表頭相同）的表格 → Docling 頁可直接補表頭。
    （kerfu Richart 卡權益：七大方案表從第 2 頁跨到第 4 頁，第 3 頁的表格沒有表頭、第一列第一欄空白）"""
    from collections import defaultdict

    from docling_core.types.doc import TableItem
    pages = defaultdict(list)
    for it, _ in doc.iterate_items(with_groups=False):   # 只有正文，頁首頁尾不算
        if it.prov:
            pages[it.prov[0].page_no].append(it)
    last_table, out = {}, {}
    for pg in sorted(pages):
        its = pages[pg]
        prev = last_table.get(pg - 1)
        first = its[0]
        cont = None
        if prev:
            rows = [[c.text.strip() for c in r] for r in first.data.grid] if isinstance(first, TableItem) else []
            same = bool(rows) and first.data.num_cols == prev["cols"] and (not rows[0][0] or rows[0] == prev["header"])
            out[pg] = dict(prev, first_table=same)
            cont = prev if same else None
        last = its[-1]
        if isinstance(last, TableItem) and last.data.num_rows:
            rows = [[c.text.strip() for c in r] for r in last.data.grid]
            if any(DOT_LEADER.search(c) for r in rows[:3] for c in r):
                continue   # 目錄（「第一章 通則……1」）：跨頁是常態、也沒有表頭，不當成延續的表格（1-1-2 開戶審核作業）
            continued = bool(cont and last is first)
            header = cont["header"] if continued else rows[0]
            body = [r for r in (rows if continued else rows[1:]) if r != header]   # 每頁重印的表頭不算資料列
            label = next((r[0] for r in reversed(body) if r and r[0]), "")
            if not label and continued:
                label = cont["label"]   # 整頁第一欄都空白：沿用更前面的列標籤
            last_table[pg] = {"header": header, "label": label, "cols": last.data.num_cols}
    return out
