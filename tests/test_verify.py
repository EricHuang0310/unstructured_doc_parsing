"""解析完整度（verify.py）：判定規則、只比對畫面上看得到的字、整份摘要、與解析流程整合"""
import pypdfium2 as pdfium
import pytest

import pipeline
from quality import verify
from conftest import FORMAT_TEST, KM, find, need


def _page(md, route="docling", status="done", note=""):
    return pipeline.PageResult(page=1, route=route, reason="", status=status, markdown=md, note=note)


LINES = ["一、存單解約應由存戶本人親自辦理", "二、經辦應核對原留印鑑與身分證件", "三、解約金額達一百萬元以上應照會存戶本人"]


def test_judge_ok_check_and_missing_lines():
    full = "\n".join(LINES)
    assert verify._judge(_page(full), verify.score(LINES, full))["status"] == "ok"
    v = verify._judge(_page(LINES[0]), verify.score(LINES, LINES[0]))       # 少了兩行
    assert v["status"] == "check" and v["missing"] == LINES[1:] and "沒有出現在結果中" in v["reason"]


def test_scattered_differences_not_flagged():
    """90–97% 但列不出找不到的行（只是零散的字、標點差異）→ 不請使用者留意"""
    src = ["分行主管辦理指休指訓查核作業時若確認理專有違反規範之異常情形時應於抽查記錄表中詳細登載"]
    out = src[0].replace("詳細", "").replace("若", "")
    sc = verify.score(src, out)
    assert 0.9 <= sc["coverage"] < 0.97 and not sc["missing"]
    assert verify._judge(_page(out), sc)["status"] == "ok"


def test_warning_and_model_and_failed():
    full = "\n".join(LINES)
    assert verify._judge(_page(full, note="⚠ VLM 輸出過長被截斷"), verify.score(LINES, full))["status"] == "check"
    assert verify._judge(_page("圖", route="vlm"), verify.score([], "圖"), "圖片")["status"] == "model"
    assert verify._judge(_page("", status="error"), None)["status"] == "failed"


def test_visible_lines_drop_text_hidden_on_screen():
    """文字層有、OCR 讀不到（被遮住 / 逐步顯示還沒出現）的行不算"""
    keep, hidden = verify.visible_lines(LINES, "一、存單解約應由存戶本人親自辦理\n二、經辦應核對原留印鑑與身分證件")
    assert keep == LINES[:2] and hidden == len(verify.norm(LINES[2]))
    assert verify.visible_lines(LINES, "")[0] == LINES        # OCR 失敗：不過濾


def test_summary_text():
    pages = [{"verify": {"status": "ok", "coverage": 1.0, "src_chars": 900}},
             {"verify": {"status": "check", "coverage": 0.8, "src_chars": 100}},
             {"verify": {"status": "model"}}]
    s = verify.summary(pages)
    assert s["check_pages"] == [2] and s["coverage"] == 0.98
    assert s["text"].startswith("可驗證的 2 頁中，1 頁完整、1 頁請留意；1 頁為圖片或掃描內容")


@pytest.mark.slow
def test_pipeline_annotates_pdf_and_word(fake_models, tmp_path):
    """Docling 頁有原文可比對 → ok；JSON 有 verify 與 verify_summary"""
    src = pdfium.PdfDocument(str(find(KM / "zuofu/data_preprocessing/0615作服更新資料提取", "1-4-6*.pdf")))
    sub = pdfium.PdfDocument.new()
    sub.import_pages(src, [5, 6])
    sub.save(str(tmp_path / "p.pdf"))
    r = pipeline.parse(tmp_path / "p.pdf")
    assert [p.verify["status"] for p in r.pages] == ["ok", "ok"]
    j = r.to_json("p.pdf")
    assert j["pages"][0]["verify"]["coverage"] >= 0.97 and "2 頁完整" in j["verify_summary"]["text"]
    w = pipeline.parse(need(FORMAT_TEST / "b.微軟Word文件" / "19-1101108.docx")).pages[0]   # 表單型 Word
    assert w.verify["status"] == "ok"
