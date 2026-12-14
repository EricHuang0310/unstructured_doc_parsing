"""PDF：文字層亂碼、還原度關卡（向量流程圖）、合併儲存格改道"""
import pypdfium2 as pdfium
import pytest

import pipeline
from conftest import DATA, KM, ZUOFU_202605, find


@pytest.fixture(scope="module")
def garbled_pdf():
    return find(KM, "*警示帳戶通報機制聯絡窗口彙總表1130301.pdf")


def test_garbled_detection():
    """亂碼頁判定、正常頁不誤判（玉山金年報第 121 頁亂碼比例 0.28）"""
    pdf = pdfium.PdfDocument(str(find(DATA, "玉山金.pdf")))
    text = lambda n: pdf[n - 1].get_textpage().get_text_range()
    assert pipeline.garbled_text_layer(text(121)) and pipeline.garbled_text_layer(text(113))
    assert not pipeline.garbled_text_layer(text(63)) and not pipeline.garbled_text_layer(text(15))


def test_garbled_page_routed_to_vlm_without_text_layer(tmp_path, garbled_pdf, fake_models):
    """亂碼頁直接走 VLM，且不把亂碼文字層交給 Gemma（原本走 Docling，整份輸出亂碼）"""
    src = pdfium.PdfDocument(str(garbled_pdf))
    assert pipeline.classify_page(src[0])[0] == "vlm"
    sub = pdfium.PdfDocument.new()
    sub.import_pages(src, [0])
    sub.save(str(tmp_path / "p1.pdf"))
    p = pipeline.parse(tmp_path / "p1.pdf").pages[0]
    assert "文字層是亂碼" in p.reason and "未參考文字層" in p.note
    assert fake_models.vlm_calls[0]["text_layer"] == ""


def test_coverage_helpers_ignore_boilerplate():
    lines = ["誠信 承諾 創新 合作", "正文第一行", "3"]
    pages = [list(lines) for _ in range(5)]
    pages[0][1] = "只出現一次的內容"

    class FakePdf(list):
        pass

    class Page:
        def __init__(self, ls): self.ls = ls
        def get_textpage(self): return self
        def get_text_range(self): return "\r\n".join(self.ls)
    got = pipeline.page_text_lines(FakePdf(Page(p) for p in pages))
    assert got[0] == ["只出現一次的內容"]                 # 標語（每頁都有）、純頁碼去掉
    assert pipeline.text_coverage(["流程圖文字共十個字元"], "流程圖文字")[0] == 0.5


@pytest.mark.slow
def test_docling_coverage_gate_and_complex_table(fake_models):
    """說明書第 4 頁（向量流程圖）Docling 只還原 31% → 改走 VLM；第 5 頁合併儲存格 → VLM；其餘 Docling"""
    f = find(ZUOFU_202605, "【說明書】*.pdf")
    r = pipeline.parse(f, workers=2)
    routes = [p.route for p in r.pages]
    assert routes == ["docling", "docling", "docling", "vlm", "vlm", "docling"]
    assert "Docling 只還原文字層 31%" in r.pages[3].reason
    assert "合併儲存格" in r.pages[4].reason
    assert all(p.status == "done" for p in r.pages)


@pytest.mark.slow
def test_body_line_mislabeled_as_page_header_rescued():
    """1-4-6 第 10 頁第一行是接續上一頁的正文，Docling 標成頁首（頁首頁尾不輸出 → 整行不見）；
    只出現在一頁的頁首頁尾要救回，每頁重複的章節頁首、頁碼仍不輸出"""
    f = find(KM / "zuofu/data_preprocessing/0615作服更新資料提取", "1-4-6*.pdf")
    pdf = pdfium.PdfDocument(str(f))
    rescued = pipeline.misplaced_furniture(pipeline.docling_convert(f), [pg.get_textpage().get_text_range() for pg in pdf])
    assert sorted(rescued) == [10]   # 其餘頁的章節頁首 / 頁尾（文字層每頁都有）不救
    assert rescued[10][0] == ["日期，並列印簽呈裝訂於「質權消滅通知書」備查。"]
    flat = [t for h, ft in rescued.values() for t in h + ft]
    assert not any("存款篇" in t or "共12頁" in t for t in flat)


def test_preview_keeps_source_pdf_for_hires_zoom(tmp_path, fake_models):
    """網頁放大檢視：預覽資料夾要留下 source.pdf（高解析度頁面圖由它即時產生）"""
    src = pdfium.PdfDocument(str(find(DATA, "玉山金.pdf")))
    sub = pdfium.PdfDocument.new()
    sub.import_pages(src, [14])
    sub.save(str(tmp_path / "p.pdf"))
    pipeline.parse(tmp_path / "p.pdf", preview_dir=tmp_path / "prev")
    assert (tmp_path / "prev" / "source.pdf").exists() and (tmp_path / "prev" / "page_1.png").exists()


@pytest.mark.slow
def test_short_attachment_page_rerouted_and_footer_not_counted(tmp_path, fake_models):
    """還原度關卡（2026-11-20 調整）：頁尾「第 N 頁；共 M 頁」不算原文；文字 ≥ 10 字就檢查。
    3-1-1 第 8 頁只有附件圖示與「參考資料：(一)(二)(三)」，Docling 輸出是空的 → 改走 VLM"""
    src = pdfium.PdfDocument(str(find(KM / "zuofu/data_preprocessing/0615作服更新資料提取", "3-1-1 概述.pdf")))
    sub = pdfium.PdfDocument.new()
    sub.import_pages(src, [7])
    sub.save(str(tmp_path / "p8.pdf"))
    assert pipeline.page_text_lines(pdfium.PdfDocument(str(tmp_path / "p8.pdf")))[0][0] == "客戶來行辦理交易"  # 頁尾行已排除
    p = pipeline.parse(tmp_path / "p8.pdf").pages[0]
    assert p.route == "vlm" and "Docling 只還原文字層 0%" in p.reason


@pytest.mark.slow
def test_richart_missing_glyphs_and_cross_page_table():
    """kerfu Richart 卡權益：第 4 頁比較表文字層缺字 → VLM；七大方案表從第 2 頁跨到第 4 頁 → 表頭與續列"""
    f = find(KM / "kerfu/data/v1/pdf", "*115年上半年台新Richart卡權益*.pdf")
    pdf = pdfium.PdfDocument(str(f))
    assert pipeline.classify_page(pdf[3])[0] == "vlm" and "缺字" in pipeline.classify_page(pdf[3])[1]
    assert pipeline.classify_page(pdf[2])[0] == "docling"
    from parsing.docling import table_continuations
    c = table_continuations(pipeline.docling_convert(f))
    assert c[3]["first_table"] and c[3]["label"] == "Pay 著刷" and c[3]["header"][1] == "回饋率"
    assert c[4]["label"] == "玩旅刷"          # 第 3 頁的延續表最後一列，給第 4 頁（VLM）當提示


@pytest.mark.slow
def test_page_top_content_kept_at_page_top():
    """Docling 閱讀順序把頁面最上方的內容排到該頁最後 → fix_reading_order 移回最前面（R07）
    第 1 頁：置中大標；第 2 頁：最上方的「(七)」和頁尾的「(二)」被歸成同一個清單群組"""
    from parsing.docling import docling_convert
    doc = docling_convert(find(DATA, "R07_人工智慧系統公平性及人為監督管理辦法.pdf"))
    p1 = doc.export_to_markdown(page_no=1, image_placeholder="")
    p2 = doc.export_to_markdown(page_no=2, image_placeholder="")
    assert p1.startswith("## 台新國際商業銀行\n\n## 人工智慧系統公平性及人為監督管理辦法\n\n## 一、 目的")
    assert p2.startswith("- (七) 人在迴圈上") and p2.rstrip().endswith("「資料蒐集及輸入」階段")
