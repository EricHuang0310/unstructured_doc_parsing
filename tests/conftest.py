"""
回歸測試共用設定

- Gemma / OCR 一律換成假的（fake_models）：結果固定、不佔共用服務
- 測試檔案在專案外（code/99_playground/data、code/06_KM；環境變數 PARSE_TEST_DATA、PARSE_TEST_KM 可改），找不到就 skip
- 不 import parse_server：它一 import 就會接管 /tmp/parse_server 的工作資料夾，影響執行中的服務
執行：.venv/bin/python -m pytest（全部，約數分鐘）；-m "not slow" 只跑快速的
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("CUDA_VISIBLE_DEVICES", "1")   # 只用 1 號卡
if (Path(__file__).resolve().parents[1] / ".venv" / "docling_models").is_dir():  # 同 parsing/docling.py
    os.environ.setdefault("HF_HUB_OFFLINE", "1")

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

CODE = PROJECT.parent                     # 專案放在 code/ 底下：DGX /raid2/Liang/liang/code；本機 D:/code
DATA = Path(os.environ.get("PARSE_TEST_DATA") or CODE / "99_playground" / "data")
FORMAT_TEST = DATA / "測試檔案" / "檔案格式測試"
PROBLEM = DATA / "測試檔案" / "問題檔案"
KM = Path(os.environ.get("PARSE_TEST_KM") or CODE / "06_KM")
ZUOFU_202605 = KM / "zuofu/data_preprocessing/作服每月定期更新資料/202605放入資料"


def pytest_configure(config):
    """暫存檔放在 code/tmp/doc_parsing/pytest（全域規則：暫存檔不放在專案內），兩台機器路徑不同所以在這裡設"""
    if not config.option.basetemp:
        base = CODE / "tmp" / "doc_parsing" / "pytest"
        base.parent.mkdir(parents=True, exist_ok=True)   # pytest 只建最後一層；程式放到別處（例如解開的壓縮檔）時上層不一定存在
        config.option.basetemp = str(base)


def need(path: Path) -> Path:
    """測試檔案不存在就 skip（資料在專案外，可能被搬動）"""
    if not path.exists():
        pytest.skip(f"找不到測試檔案：{path}")
    return path


def find(root: Path, pattern: str) -> Path:
    hits = sorted(root.rglob(pattern)) if root.exists() else []
    if not hits:
        pytest.skip(f"找不到測試檔案：{root}/**/{pattern}")
    return hits[0]


class FakeModels:
    """記錄每次呼叫的參數；fail_on={第幾次 vlm 呼叫: 例外} 可模擬單頁失敗"""

    def __init__(self):
        self.vlm_calls = []
        self.fail_on = {}

    def vlm(self, png, prompt, text_layer="", ocr_text="", max_tokens=8192, timeout=600, info=None):
        self.vlm_calls.append({"text_layer": text_layer, "ocr_text": ocr_text, "prompt": prompt})
        n = len(self.vlm_calls)
        if n in self.fail_on:
            raise self.fail_on[n]
        if info is not None:
            info.update(truncated=False, retried=False, tokens=10)
        return f"VLM 第 {n} 次輸出"


@pytest.fixture
def fake_models(monkeypatch):
    from inference import vlm_common
    from inference import vlm_pictures
    fm = FakeModels()
    monkeypatch.setattr(vlm_common, "vlm", fm.vlm)
    monkeypatch.setattr(vlm_common, "ocr", lambda *a, **k: "OCR 文字")
    monkeypatch.setattr(vlm_common, "llm", lambda *a, **k: "模型摘要")
    monkeypatch.setattr(vlm_pictures, "describe", lambda png, name, use_ocr=True: "【圖片說明】假描述")
    monkeypatch.setattr(vlm_pictures, "describe_drawing", lambda png, name, texts, edges=None: "【圖片說明】假圖形描述")
    return fm
