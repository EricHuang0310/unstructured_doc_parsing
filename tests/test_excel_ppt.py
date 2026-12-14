"""Excel 繪圖物件 / 儲存格內圖片 / 內嵌 Visio、PPT 圖表數據、空白工作表"""
import zipfile

import openpyxl
import pytest

from parsing import embedded_objects
from parsing import excel_drawings
import pipeline
from parsing import ppt_charts
from conftest import DATA, FORMAT_TEST, PROBLEM, find, need


def _blocks(path, sheet):
    z = zipfile.ZipFile(path)
    ws = openpyxl.load_workbook(path)[sheet]
    return excel_drawings.blocks(excel_drawings.read_objects(z, excel_drawings.sheet_paths(z)[sheet], ws))


def test_excel_flowchart_shapes_read():
    """A-01 流程圖：19 個方塊、15 條箭頭（openpyxl / Docling 原本 0/19）→ 一個要渲染的區塊"""
    bl = _blocks(need(PROBLEM / "A-01-01-001印鑑作業_步驟圖.xlsx"), "01. 流程圖(Example)")
    render = [b for b in bl if b.needs_render]
    assert len(render) == 1 and render[0].ref == "B3:N30"
    assert "5.1 為保戶" in render[0].texts and "8. 公文系統回文" in render[0].texts


def test_excel_blocks_split_per_row():
    """B-11 每列一組截圖＋編號：要分成多個區塊（同一格的合併），不能整張擠成一塊"""
    bl = _blocks(need(PROBLEM / "B-11-01-001債權憑證保管袋控管作業＿流程圖.xlsx"), "4.1.2、4.1.3商金新案件、舊案續約案件")
    refs = [b.ref for b in bl if b.needs_render]
    assert len(refs) == 7 and len(set(refs)) == len(refs)


def test_in_cell_image():
    f = find(DATA, "31.常見問題QA.xlsx")
    z = zipfile.ZipFile(f)
    cells = excel_drawings.in_cell_images(z, excel_drawings.sheet_paths(z)["交易"])
    assert [c for c, _ in cells] == ["B76"]


def test_embedded_visio_flow():
    """G-03 .xls 第一個工作表的「圖」其實是內嵌 Visio（LibreOffice 轉 xlsx 會丟掉）；連接線還原流程"""
    emb = embedded_objects.extract(need(PROBLEM / "G-03-05-003 網行銀客訴_步驟圖.xls"))
    visio = [e for e in emb if e.kind == "Visio 繪圖"]
    assert len(visio) == 1 and visio[0].sheet == "流程圖"
    edges = embedded_objects.visio_pages(visio[0].data)[0]["edges"]
    assert edges[0] == "開始 → 1.處窗口派件"
    assert "4.評估功能是否 需委外調整 →（Y）4.2廠商估價與工時" in edges


def test_ppt_chart_data():
    """季報：類別 2025.1 不能變 2025.10（VLM 讀錯過）；數值依圖上格式；成長率依副軸百分比"""
    from pptx import Presentation
    prs = Presentation(str(find(DATA, "20250529季報*.pptx")))
    md22, n = ppt_charts.slide_charts(prs.slides[21])
    assert n == 1 and "| 2025.1 | 42,302 | 14,993 |" in md22
    md34, _ = ppt_charts.slide_charts(prs.slides[33])
    assert "| 2024.4 | 9,884 | 0.2% |" in md34
    md5, _ = ppt_charts.slide_charts(prs.slides[4])
    assert "| 凱基 | 23 |" in md5      # 快取格式 #,##0：22.92 → 23，與圖上一致


@pytest.mark.slow
def test_empty_sheets_noted(fake_models):
    p = pipeline.parse(need(FORMAT_TEST / "d.微軟Excel文件" / "SO-021-F01 媒體室進出人員登記表_v1.0.xls")).pages
    assert [x.note for x in p[1:]] == ["空白工作表", "空白工作表"] and p[0].markdown
