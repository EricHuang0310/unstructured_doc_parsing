"""文字編碼、CSV、後處理（tidy）、VLM 輸出清理（clean）"""
import pytest

import pipeline
from inference import vlm_common
from conftest import FORMAT_TEST, need

TEXT = FORMAT_TEST / "a.文本檔案"


# ---------------------------------------------------------------- 編碼（2026-11-11：UTF-16 原本落到 latin-1 整份亂碼）

@pytest.mark.parametrize("name, enc", [("編碼測試_utf16BE.txt", "utf-16"), ("編碼測試_utf16LE.txt", "utf-16"),
                                       ("編碼測試_big5.txt", "cp950"), ("編碼測試_utf8.txt", "utf-8-sig")])
def test_encodings(name, enc):
    text, got = pipeline.decode_text(need(TEXT / name).read_bytes())
    assert got == enc
    assert "多元金融_外國股票&ETF" in text


@pytest.mark.parametrize("codec", ["utf-16-le", "utf-16-be"])
def test_utf16_without_bom(codec):
    data = "Hello 測試 123\r\n".encode(codec) * 20
    text, got = pipeline.decode_text(data)
    assert got == codec and text.startswith("Hello 測試")


def test_utf8_chinese_not_mistaken_for_utf16():
    assert pipeline.decode_text("純中文內容沒有英文字".encode("utf-8") * 50)[1] == "utf-8-sig"


# ---------------------------------------------------------------- CSV 體檢（81MB psql 匯出原本輸出 0 字）

def test_csv_messy_falls_back_to_text():
    rows = ["-" * 40, "Time: 0.486 ms", "a,b,c,d,e,f"] + [f"{i},x,y,z,w,v" for i in range(50)]
    rows += ["內容換行 沒加引號"] * 3 + ["1,2,3,4,5,6,7,8,9"] * 3 + [""] * 10
    how, body, why = pipeline.csv_check("\n".join(rows))
    assert how == "text" and "欄位數不一致" in why


def test_csv_preface_lines_split_off():
    text = "報表名稱：測試\n產生時間：2026\n" + "\n".join(["欄1,欄2,欄3"] + [f"{i},{i},{i}" for i in range(30)])
    how, body, why = pipeline.csv_check(text)
    assert how == "table" and body.startswith("欄1,欄2,欄3") and "表頭前 2 行" in why


def test_csv_normal_untouched():
    text = "\n".join(["a,b,c"] + [f"{i},{i},{i}" for i in range(20)])
    assert pipeline.csv_check(text) == ("table", text, "")


# ---------------------------------------------------------------- tidy

def test_tidy_removes_empty_headings():
    assert pipeline.tidy("# 標題\n\n## \n\n內文\n###\n## 小節") == "# 標題\n\n內文\n## 小節"


def test_tidy_table_duplicate_header_and_empty_columns():
    md = "\n".join(["| **Tag** | **Dim** | 進步 | | |", "|---|---|---|---|---|", "| **Tag** | **Dim** | 進步 | | |",
                    "| A | 768 | 8% | | |", "| B \\| C | 512 | 7% | | |"])
    out = pipeline.tidy(md).splitlines()
    assert out[0] == "| **Tag** | **Dim** | 進步 |"
    assert len(out) == 4                       # 重複的表頭刪掉
    assert out[3] == "| B \\| C | 512 | 7% |"   # 跳脫的 | 不拆欄


def test_tidy_keeps_identical_data_rows():
    md = "| 正常 | 表 |\n|---|---|\n| 1 | 2 |\n| 1 | 2 |"
    assert pipeline.tidy(md).count("| 1 | 2 |") == 2


# ---------------------------------------------------------------- VLM 輸出清理（LaTeX、捏造的圖片網址）

@pytest.mark.parametrize("raw, want", [
    ("□ $\\square$ 同意 $\\checkmark$", "□ □ 同意 ✓"),
    ("近 $\\square 1$ 年 $\\square 2$ 年", "近 □1 年 □2 年"),
    ("屬性：$\\square 1 \\square 2 \\square 3$", "屬性：□1 □2 □3"),
    ("A $\\rightarrow$ B", "A → B"),
    ("前 ![系統操作畫面截圖](https://example.com/image.png) 後", "前 （圖：系統操作畫面截圖） 後"),
    ("![](http://x/y.png)空", "空"),
])
def test_clean_latex_and_fake_images(raw, want):
    assert vlm_common.clean(raw) == want


@pytest.mark.parametrize("raw", ["網路預約優惠價(NT$)：1,350；(NT$1,350)", "$\\frac{1}{2}$ 保留"])
def test_clean_leaves_currency_and_unknown_latex(raw):
    assert vlm_common.clean(raw) == raw


def test_underscore_runs_collapsed():
    """簽名欄底線：Gemma 曾在「\\_」上陷入重複輸出到被截斷（合規電台 115.3.11 第 27 頁）；保留程式識別字"""
    from inference import vlm_common as vc
    out = vc.clean("客戶親簽：" + "\\_" * 200 + "\n日期：________\n欄位 a_b、__init__")
    assert out == "客戶親簽：＿＿＿\n日期：＿＿＿\n欄位 a_b、__init__"


def test_repeat_loop_detected_and_trimmed():
    """截斷時結尾陷入重複（作服 530 份中 5 次截斷全是這種）：偵測、縮成 3 次並註明；正常表格不誤判"""
    from inference import vlm_common as vc
    looped = "| 經辦 | 啟核 |\n" + "啟核：（空白） " * 300 + "啟核：（"
    assert vc.repeat_tail(looped).group(1) == "啟核：（空白） "
    assert vc._cut_loop(looped).endswith("啟核：（空白） " * 3 + "…（重複輸出已省略）")
    table = "\n".join(f"| {i} | □ 是 □ 否 |" for i in range(1, 30))
    assert vc.repeat_tail(table) is None


def test_azure_table_markdown():
    """Azure OCR 的表格 → Markdown：合併儲存格的值填入涵蓋的每一格、勾選框轉符號、直線跳脫"""
    from inference import vlm_common as vc
    t = {"rowCount": 3, "columnCount": 3, "cells": [
        {"rowIndex": 0, "columnIndex": 0, "content": "ORG"}, {"rowIndex": 0, "columnIndex": 1, "content": "內容"},
        {"rowIndex": 0, "columnIndex": 2, "content": "檔案"},
        {"rowIndex": 1, "columnIndex": 0, "content": "055"}, {"rowIndex": 1, "columnIndex": 1, "content": ":selected: 無限卡"},
        {"rowIndex": 1, "columnIndex": 2, "rowSpan": 2, "content": "請參考 Mail|說明"},
        {"rowIndex": 2, "columnIndex": 0, "content": "100"}, {"rowIndex": 2, "columnIndex": 1, "content": ":unselected: 賓士卡"}]}
    assert vc.azure_table_md(t).split("\n") == [
        "| ORG | 內容 | 檔案 |", "|---|---|---|",
        "| 055 | ☑ 無限卡 | 請參考 Mail\\|說明 |", "| 100 | □ 賓士卡 | 請參考 Mail\\|說明 |"]


def test_missing_glyph_detection():
    """文字層缺字：字型缺 Unicode 對應，名稱讀成空白（「、 、 、」）；正常文字不誤判"""
    from quality.text import missing_glyphs
    broken = "網購平台｜蝦皮、 、酷澎、 、 、 、東森、博客來；線上 ｜ 星、 、 、 、"
    assert missing_glyphs(broken) >= 5
    assert missing_glyphs("超商量販｜7-11 及全家、家樂福、大買家；通勤交通｜臺鐵、高鐵、Uber") == 0


def test_continue_table():
    """跨頁表格：換上前一頁的表頭、標示續表、第一列第一欄空白時填「上一列（續）」"""
    from parsing.tidy import continue_table
    md = "| | | *如屬不回饋項目 |\n|---|---|---|\n| 天天刷 | 3.3% | 超商 |"
    out = continue_table(md, ["方案", "回饋率", "說明"], "Pay 著刷")
    assert out.split("\n") == ["（續上頁表格）", "", "| 方案 | 回饋率 | 說明 |", "|---|---|---|",
                               "| Pay 著刷（續） |  | *如屬不回饋項目 |", "| 天天刷 | 3.3% | 超商 |"]
    assert continue_table(md, ["方案", "說明"], "X") == md          # 欄數不同：不動


def test_continue_table_repeated_header():
    """原檔每頁重印表頭：延續的是表頭下第一列（保險商品送件說明書第 7 頁）"""
    from parsing.tidy import continue_table
    md = "| 權責人員 | 流程 |\n|---|---|\n| | 明書」上。 |\n| 業務員 | 進件 |"
    out = continue_table(md, ["權責人員", "流程"], "覆核主管").split("\n")
    assert out[:5] == ["（續上頁表格）", "", "| 權責人員 | 流程 |", "|---|---|", "| 覆核主管（續） | 明書」上。 |"]
