"""容器（郵件、壓縮檔、Excel 內嵌物件）裡的檔案：遞迴解析後併入父結果"""
import time
from pathlib import Path

from domain.errors import LOCK_FILE_MSG, friendly_error
from domain.formats import CONTAINER_SUFFIXES, SUPPORTED
from domain.result import PageResult, ParseResult


MAX_NESTED_DEPTH = 2   # 郵件 / 壓縮檔內再內嵌郵件 / 壓縮檔，最多拆幾層


def parse_child(res: ParseResult, f: Path, label: str, src_name: str, key: str, route: str,
                preview_dir: Path | None, mode: str, workers: int, depth: int, notify) -> None:
    """容器（郵件、壓縮檔）裡的一個檔案：遞迴 parse()，結果併入 res（每頁一筆，標題加上 label、source 加上 src_name）"""
    suf = f.suffix.lower()
    if suf not in SUPPORTED:
        res.pages.append(PageResult(page=len(res.pages) + 1, route=route, title=label, reason="內含檔案", status="done",
                                    note=f"不支援的格式（{suf or '無副檔名'}），未解析", source=[src_name]))
        return
    if suf in CONTAINER_SUFFIXES and depth >= MAX_NESTED_DEPTH:
        res.pages.append(PageResult(page=len(res.pages) + 1, route=route, title=label, reason="內含郵件或壓縮檔",
                                    status="done", note=f"郵件 / 壓縮檔內嵌超過 {MAX_NESTED_DEPTH} 層，未再拆解",
                                    source=[src_name]))
        return
    sub_prev = preview_dir / key if preview_dir else None
    t1 = time.perf_counter()
    try:
        from parsing.dispatch import parse   # 延遲 import：dispatch 也依賴本模組
        sub = parse(f, preview_dir=sub_prev, mode=mode, workers=workers, depth=depth + 1, ctl=res.ctl)
    except Exception as e:  # noqa: BLE001
        known = friendly_error(e)
        note = known[1] if known else (LOCK_FILE_MSG if str(e) == LOCK_FILE_MSG else f"{type(e).__name__}: {str(e)[:200]}")
        res.pages.append(PageResult(page=len(res.pages) + 1, route=route, title=label, reason="內含檔案", status="error",
                                    note=note, source=[src_name]))
        notify()
        return
    if sub.kind == "flow":  # Word、網頁等：整份一列
        sp = sub.pages[0]
        res.pages.append(PageResult(
            page=len(res.pages) + 1, route=sp.route, title=label, reason=sp.reason, status=sp.status,
            markdown=sp.markdown, seconds=time.perf_counter() - t1, note=sp.note, preview_html=sp.preview_html,
            preview_images=[f"{key}/page_{n}" for n in range(1, sub.preview_pages + 1)],
            source=[src_name] + sp.source, source_page=sp.source_page, meta=sp.meta, verify=sp.verify))
    else:
        for sp in sub.pages:
            sub_title = sp.title or (f"第 {sp.page} 頁" if len(sub.pages) > 1 else "")
            imgs = [f"{key}/{k}" for k in sp.preview_images] or (
                [f"{key}/page_{sp.page}"] if not sp.preview_html and sp.page <= sub.preview_pages else [])
            res.pages.append(PageResult(
                page=len(res.pages) + 1, route=sp.route, title=label + (f"・{sub_title}" if sub_title else ""),
                reason=sp.reason, status=sp.status, markdown=sp.markdown, seconds=sp.seconds, note=sp.note,
                preview_html=sp.preview_html, preview_images=imgs,
                source=[src_name] + sp.source, source_page=sp.source_page, meta=sp.meta, verify=sp.verify))
    notify()
