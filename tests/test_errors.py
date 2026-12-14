"""加密、鎖定檔、損毀檔、局部失敗（一頁 / 一個附件 / Docling / Excel 工作表）"""
import io
import shutil
import subprocess
import zipfile

import pytest
import requests

import parsing.pdf
import pipeline
from conftest import ZUOFU_202605, find, need


def _docx(path, text="測試內容"):
    from docx import Document
    d = Document()
    d.add_paragraph(text)
    d.save(path)
    return path


def _encrypt_ooxml(src, dst, password):
    from msoffcrypto.format.ooxml import OOXMLFile
    out = io.BytesIO()
    with open(src, "rb") as f:
        OOXMLFile(f).encrypt(password, out)
    dst.write_bytes(out.getvalue())
    return dst


# ---------------------------------------------------------------- 加密（2026-11-10）

def test_encrypted_docx(tmp_path):
    f = _encrypt_ooxml(_docx(tmp_path / "plain.docx"), tmp_path / "enc.docx", "pw1234")
    with pytest.raises(pipeline.EncryptedFileError) as e:
        pipeline.parse(f)
    assert str(e.value) == "檔案已加密，無法解析" and pipeline.friendly_error(e.value)[0] == "file_encrypted"


def test_default_password_xlsx_is_parsed(tmp_path):
    """Excel「保護活頁簿」用內建預設密碼 VelvetSweatshop，開檔不用密碼 → 照常解析"""
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active["A1"] = "機密"
    wb.save(tmp_path / "plain.xlsx")
    f = _encrypt_ooxml(tmp_path / "plain.xlsx", tmp_path / "default.xlsx", "VelvetSweatshop")
    assert pipeline.encryption_kind(f) == "Office 預設密碼"
    assert "機密" in pipeline.parse(f).pages[0].markdown


@pytest.mark.skipif(not shutil.which("7z"), reason="沒有 7z")
def test_encrypted_zip(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    subprocess.run(["7z", "a", "-tzip", "-ppw1234", str(tmp_path / "enc.zip"), str(tmp_path / "a.txt")], capture_output=True, check=True)
    with pytest.raises(pipeline.EncryptedFileError):
        pipeline.parse(tmp_path / "enc.zip")


# ---------------------------------------------------------------- 鎖定檔、損毀檔（2026-11-11）

def test_lock_file_rejected(tmp_path):
    f = tmp_path / "~$報表.xlsx"
    f.write_bytes(b"\x00" * 165)
    with pytest.raises(ValueError, match="暫存鎖定檔"):
        pipeline.parse(f)


@pytest.mark.parametrize("name", ["fake.xlsx", "fake.docx", "fake.pdf"])
def test_corrupted_files_friendly_error(tmp_path, name):
    f = tmp_path / name
    f.write_bytes(b"not a real file at all")
    with pytest.raises(Exception) as e:
        pipeline.parse(f)
    code, msg = pipeline.friendly_error(e.value)
    assert code == "file_corrupted" and "副檔名與內容不符" in msg


# ---------------------------------------------------------------- 局部失敗（2026-11-17）

def test_failed_attachment_in_zip(tmp_path, fake_models):
    """壓縮檔內一個損毀檔：該筆 error，其他照常；failed_pages、Markdown 標記"""
    (tmp_path / "ok.txt").write_text("正常的文字內容")
    (tmp_path / "broken.docx").write_bytes(b"garbage")
    with zipfile.ZipFile(tmp_path / "mixed.zip", "w") as z:
        z.write(tmp_path / "ok.txt", "ok.txt")
        z.write(tmp_path / "broken.docx", "broken.docx")
    r = pipeline.parse(tmp_path / "mixed.zip")
    j = r.to_json("mixed.zip")
    status = {p["title"]: p["status"] for p in j["pages"]}
    assert status["「broken.docx」"] == "error" and status["「ok.txt」"] == "done"
    assert j["failed_pages"] == [2]
    assert "⚠ 解析失敗：檔案損毀" in r.markdown() and "正常的文字內容" in r.markdown()


def test_single_vlm_page_failure(fake_models):
    """第 2 頁 Gemma 逾時：只有那頁 error，其他頁完成"""
    f = need(ZUOFU_202605 / "即時報報-開戶服務標準話術115.05.29.pdf")   # 5 頁橫式，全部走 VLM
    fake_models.fail_on = {2: requests.exceptions.ReadTimeout("Gemma 600 秒沒回應")}
    r = pipeline.parse(f, workers=1)
    assert [p.status for p in r.pages] == ["done", "error", "done", "done", "done"]
    assert "ReadTimeout" in r.pages[1].note
    assert r.to_json(f.name)["failed_pages"] == [2]


def test_docling_failure_falls_back_to_vlm(fake_models, monkeypatch):
    """Docling 整份失敗：原本走 Docling 的頁全部改走 VLM（原本整份 error）"""
    f = find(ZUOFU_202605, "【說明書】*.pdf")
    monkeypatch.setattr(parsing.pdf, "docling_convert", lambda path: (_ for _ in ()).throw(RuntimeError("記憶體不足")))
    r = pipeline.parse(f, workers=2)
    assert all(p.route == "vlm" and p.status == "done" for p in r.pages)
    assert "Docling 解析失敗（RuntimeError" in r.pages[0].reason


def test_excel_sheet_extras_failure_keeps_cells(fake_models, monkeypatch):
    """單一工作表的圖表 / 圖形出錯：該工作表保留儲存格內容並加註，整份不失敗"""
    import openpyxl
    from parsing import excel_extras
    from conftest import DATA
    f = find(DATA, "表頭測試.xlsx")
    real, calls = excel_extras.sheet_extras, {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("圖表定義損毀")
        return real(*a, **k)
    monkeypatch.setattr(excel_extras, "sheet_extras", flaky)
    r = pipeline.parse(f)
    assert all(p.status == "done" for p in r.pages)
    assert "圖表與圖形處理失敗（ValueError" in r.pages[1].note and r.pages[1].markdown
    assert r.to_json(f.name)["warning_pages"] == [2]
