"""壓縮檔：安全解壓 → 清單 + 每個檔案遞迴解析"""
import html
import time
from pathlib import Path

from domain.errors import EncryptedFileError
from domain.formats import SUPPORTED
from domain.result import PageResult, ParseResult, mark_stopped
from parsing.container import parse_child


def _archive_listing(arc, name: str) -> tuple[str, str]:
    """壓縮檔內容清單 → (Markdown, 預覽 HTML)"""
    def status(e):
        if e.file is None:
            return e.note or "略過"
        return "解析" if e.file.suffix.lower() in SUPPORTED else f"不支援（{e.file.suffix.lower() or '無副檔名'}）"
    rows = [(e.path, f"{e.size:,}", status(e)) for e in arc.entries]
    md = [f"## 壓縮檔「{name}」", "", f"- 格式：{arc.kind}", f"- 檔案數：{len(arc.entries)}"]
    if arc.skipped:
        md.append(f"- 略過系統檔：{arc.skipped} 個（__MACOSX、.DS_Store 等）")
    if arc.error:
        md.append(f"- **{arc.error}**")
    if rows:
        md += ["", "| 路徑 | 大小（bytes） | 處理 |", "|---|---|---|"]
        md += ["| " + p.replace("|", "\\|") + f" | {s} | {st} |" for p, s, st in rows]
    trs = "".join(f"<tr><td>{html.escape(p)}</td><td style='text-align:right'>{s}</td><td>{html.escape(st)}</td></tr>"
                  for p, s, st in rows)
    head = f"<div class='srcpre'>{html.escape(arc.error)}</div>" if arc.error else ""
    preview = head + (f"<table class='sheet'><thead><tr><th>路徑</th><th>大小（bytes）</th><th>處理</th></tr></thead>"
                      f"<tbody>{trs}</tbody></table>" if rows else "")
    return "\n".join(md), preview


def parse_archive(path: Path, res: ParseResult, preview_dir: Path | None, mode: str, workers: int, notify,
                  work: Path, depth: int) -> None:
    from parsing import archive_parts as ap

    res.kind = "paged"
    t0 = time.perf_counter()
    res.message = "解壓縮"
    notify()
    arc = ap.extract(path, work / "x")
    if arc.encrypted:
        raise EncryptedFileError("加密壓縮檔")
    md, preview = _archive_listing(arc, path.name)
    files = [e for e in arc.entries if e.file is not None]
    head = PageResult(page=1, route="archive", title="壓縮檔內容", reason=f"{arc.kind} 壓縮檔・{len(files)} 個檔案",
                      status="error" if arc.error else "done", markdown=md, preview_html=preview,
                      seconds=time.perf_counter() - t0, note=arc.error,
                      meta={"archive": {"format": arc.kind, "files": [e.path for e in arc.entries],
                                        "skipped": arc.skipped, "error": arc.error}})
    res.pages.append(head)
    notify()
    for i, e in enumerate(files, 1):
        if res.ctl.stopped():
            p = PageResult(page=len(res.pages) + 1, route="archive", title=f"「{e.path}」", reason="內含檔案",
                           source=[e.path])
            mark_stopped(p, res.ctl.reason)
            res.pages.append(p)
            continue
        res.message = f"解析壓縮檔內檔案 {i}/{len(files)}：{e.path}"
        notify()
        parse_child(res, e.file, f"「{e.path}」", e.path, f"z{i}", "archive", preview_dir, mode, workers, depth, notify)
    res.message = ""
    notify()
