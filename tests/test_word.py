"""Word：表單型（版面座標重組）、一般 Word 不受影響"""
import io

import pytest

from parsing import form_docx
import pipeline
from conftest import FORMAT_TEST, need

WORD = FORMAT_TEST / "b.微軟Word文件"


def test_form_detection():
    """只有文字方塊內文字 ≥ 三成的才算表單（港股委託限價：429 個浮動物件，但是 PDF 轉成的規章）"""
    assert form_docx.is_form(need(WORD / "19-1101108.docx"))
    for name in ["港股委託限價.docx", "TLAC.docx", "2.憑證.docx"]:
        assert not form_docx.is_form(need(WORD / name))


def test_form_docx_layout(fake_models):
    """19-1101108（股務 457 申請書）：欄位表格、直排詞併回、Wingdings 符號、涵蓋率 100%、不跑 Docling"""
    p = pipeline.parse(need(WORD / "19-1101108.docx")).pages[0]
    assert "表單型文件，依版面座標重組" in p.note and p.meta["form_layout"]["coverage"] >= 0.99
    for text in ["請股東務必將此聯交予", "認證欄", "粗黑體字（③、⑥）", "□紅利", "| 交易代號 | 交易日期 | 轉出帳號"]:
        assert text in p.markdown, text
    assert "\n經辦\n主管\n" in p.markdown   # 兩個分開的欄位標籤（x 不同），不能併成一個詞
    assert p.seconds < 30   # 原本 Docling 147 秒


def test_form_pictures_dedup(tmp_path):
    """表單路線直接讀嵌入圖片（word/media），相同的圖只描述一次"""
    from docx import Document
    from docx.shared import Cm
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (300, 120), "white").save(buf, format="PNG")
    d = Document()
    d.add_picture(io.BytesIO(buf.getvalue()), width=Cm(5))
    d.add_picture(io.BytesIO(buf.getvalue()), width=Cm(5))
    d.save(tmp_path / "img.docx")
    assert len(form_docx.pictures(tmp_path / "img.docx")) == 1


@pytest.mark.slow
def test_normal_word_unchanged(fake_models):
    """一般 Word 照舊走 Docling（不是表單型、沒有表單備註）"""
    p = pipeline.parse(need(WORD / "2.憑證.docx")).pages[0]
    assert "表單型" not in p.note and "form_layout" not in p.meta
    assert len(p.markdown) > 5000
