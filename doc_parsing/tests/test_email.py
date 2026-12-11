"""郵件：純文字 .eml、MIME、Outlook 內部檔案、貼上的 Excel 表格"""
from email.message import EmailMessage

import pipeline
from conftest import FORMAT_TEST, need

MAIL = FORMAT_TEST / "g.郵件檔案"


def test_plain_text_eml(fake_models):
    """Outlook「另存純文字」的 Big5 檔、副檔名 .eml（原本整份「（無本文）」）"""
    r = pipeline.parse(need(MAIL / "RE 信件測試.eml"))
    p = r.pages[0]
    assert "不是標準郵件格式（MIME）" in p.note
    assert "## RE: 信件測試" in p.markdown and "寄件者：紀昌賢" in p.markdown
    assert "第一條" in p.markdown and len(p.markdown) > 3000


def test_mime_eml_with_outlook_internal_file(tmp_path, fake_models):
    """標準 MIME；oledata.mso 是 Outlook 內部檔案，不當附件"""
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "a@x.com", "b@x.com", "MIME 測試"
    m.set_content("這是 MIME 本文")
    m.add_attachment(b"\xd0\xcf\x11\xe0" + b"\0" * 100, maintype="application", subtype="octet-stream", filename="oledata.mso")
    m.add_attachment("附件內容".encode(), maintype="text", subtype="plain", filename="說明.txt")
    (tmp_path / "t.eml").write_bytes(bytes(m))
    r = pipeline.parse(tmp_path / "t.eml")
    titles = [p.title for p in r.pages]
    assert not any("oledata" in t for t in titles)
    assert any("說明.txt" in t for t in titles)
    assert "略過 Outlook 內部檔案 1 個" in r.pages[0].note


def test_outlook_pasted_excel_table(fake_models):
    """表頭 rowspan=2 被複製一份、列尾間隔格變空欄（mvp7 郵件）"""
    md = pipeline.parse(need(MAIL / "mvp7測試（表格）.msg")).pages[0].markdown
    lines = [l for l in md.splitlines() if l.startswith("|")]
    assert lines[0].count("**Tag**") == 1 and "**Tag**" not in lines[2]      # 第一列資料不再是表頭
    assert not any(l.rstrip().endswith("| | |") for l in lines)             # 沒有整欄空白
