"""解析結果：ParseResult（聚合根）、PageResult（筆）、停止控制、JSON / Markdown 輸出、失敗與警告筆"""
import re
import time
from dataclasses import dataclass, field
from pathlib import Path




@dataclass
class PageResult:
    page: int
    route: str                 # docling / vlm / docx / excel / email / archive
    reason: str
    title: str = ""            # 投影片編號、工作表名稱等
    status: str = "pending"    # pending / running / done / error / cancelled（取消或逾時未處理）
    markdown: str = ""
    seconds: float = 0.0
    note: str = ""
    preview_html: str = ""     # 沒有頁面圖片時（Excel、網頁、文字檔）左側改顯示的 HTML
    preview_images: list[str] = field(default_factory=list)  # 左側預覽圖（preview_dir 下的相對路徑，不含 .png）
    source: list[str] = field(default_factory=list)          # 內容來源檔的路徑（空＝上傳的檔案本身；郵件附件依層列出）
    source_page: int | None = None                           # 在來源檔裡的頁碼（PDF 頁、投影片頁、工作表順序）
    meta: dict = field(default_factory=dict)                 # 補充資料：郵件表頭、工作表名稱、投影片編號等
    verify: dict = field(default_factory=dict)               # 解析完整度（verify.py）：status ok / check / model / failed / na


# 內容可能不完整的備註（頁面本身完成，但其中一部分失敗或被截斷）
_WARNING_RE = re.compile(r"描述失敗|被截斷|處理失敗|圖片未描述 \d+ 張|OCR 失敗|重組失敗")


def verify_summary(pages: list[dict]) -> dict:
    from quality import verify
    return verify.summary(pages)


def page_issues(pages: list[dict]) -> dict:
    """[{status, note}] → {"failed_pages": [序號…], "warning_pages": [序號…]}（序號從 1 起，與 JSON 的 index 相同）
    failed：整頁沒有內容（status=error）；warning：有內容但可能不完整（圖片描述失敗、輸出截斷、OCR 失敗…）"""
    failed = [i for i, p in enumerate(pages, 1) if p.get("status") == "error"]
    warning = [i for i, p in enumerate(pages, 1) if p.get("status") == "done" and _WARNING_RE.search(p.get("note") or "")]
    return {"failed_pages": failed, "warning_pages": warning}


def page_record(index: int, p: PageResult, content: str | None = None) -> dict:
    """JSON 輸出的一筆；content 可另外傳入（網頁顯示用截斷版）"""
    return {
        "index": index,
        "source": p.source,
        "source_page": p.source_page,
        "title": p.title,
        "route": p.route,
        "reason": p.reason,
        "status": p.status,
        "note": p.note,
        "meta": p.meta,
        "verify": p.verify,
        "content": p.markdown if content is None else content,
    }


class Control:
    """合作式停止：每個步驟（頁、圖片、附件）開始前檢查 stopped()，非空就不再處理、標成未處理。
    無法中斷進行中的單一步驟（一次 Docling 解析、一次 Gemma 呼叫），要等它結束。"""

    def __init__(self, timeout: float | None = None):
        self.timeout = timeout
        self.deadline = time.time() + timeout if timeout else None
        self.reason = ""

    def cancel(self, reason: str = "使用者取消") -> None:
        if not self.reason:
            self.reason = reason

    def stopped(self) -> str:
        if not self.reason and self.deadline and time.time() > self.deadline:
            t = self.timeout
            self.reason = f"超過工作時間上限（{t / 60:g} 分鐘）" if t >= 60 else f"超過工作時間上限（{t:.0f} 秒）"
        return self.reason


def mark_stopped(p: "PageResult", reason: str) -> None:
    p.status = "cancelled"
    p.note = "、".join(x for x in [p.note, f"未處理：{reason}"] if x)


@dataclass
class ParseResult:
    kind: str                                  # paged：每頁各自一段；flow：整份一段（docx）
    pages: list[PageResult] = field(default_factory=list)
    preview_pages: int = 0                     # 左側預覽圖頁數
    message: str = ""
    ctl: Control = field(default_factory=Control, repr=False)  # 停止控制（取消、總時間上限）；子文件共用同一個
    verify_source: tuple = field(default=("none", None), repr=False)  # 完整度檢查的原文：(pdf / docx / xlsx / image, 路徑)

    def to_json(self, filename: str, mode: str = "auto") -> dict:
        """結構化輸出：每頁（或工作表、郵件本文、附件頁）一筆"""
        from datetime import datetime, timezone, timedelta
        tz = timezone(timedelta(hours=8))
        return {
            "file": filename,
            "file_type": Path(filename).suffix.lower(),
            "parsed_at": datetime.now(tz).isoformat(timespec="seconds"),
            "mode": mode,
            "kind": self.kind,
            "page_count": len(self.pages),
            **page_issues([{"status": p.status, "note": p.note} for p in self.pages]),
            "verify_summary": verify_summary([{"verify": p.verify} for p in self.pages]),
            "pages": [page_record(i, p) for i, p in enumerate(self.pages, 1)],
        }

    def markdown(self) -> str:
        """失敗的頁在頁標記註明原因（不寫進內文，避免污染知識庫內容）"""
        def fail(p):
            return f" ⚠ 解析失敗：{p.note}" if p.status == "error" else ""
        if self.kind == "flow":
            if not self.pages:
                return ""
            p = self.pages[0]
            return f"<!--{fail(p)} -->" if p.status == "error" and not p.markdown else p.markdown
        return "\n\n".join(f"<!-- page {p.page}{' ' + p.title if p.title else ''}{fail(p)} -->\n{p.markdown}" for p in self.pages)
