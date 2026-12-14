"""
文件解析服務：網頁介面 ＋ 給系統呼叫的 API（/api/v1）

啟動：./serve.sh start（或 CUDA_VISIBLE_DEVICES=1 .venv/bin/python parse_server.py [--port 25700]）
網址：http://10.13.60.113:25700　　API 文件（自動產生）：http://10.13.60.113:25700/docs

- 每份工作在獨立子程序執行（job_manager.py），可同時處理多份；卡住可強制中止，不影響其他工作
- 不使用資料庫：狀態與結果在 /tmp/parse_server/<job_id>/，呼叫端取完結果後刪除，或完成後保留 24 小時自動清除
- 不驗證身分：pid 只是呼叫端標示；知道 job_id 就能取結果（job_id 為 32 碼隨機值）
"""
import argparse
import base64
import binascii
import os
import re
import threading
import time
from pathlib import Path
from typing import Literal
from urllib.parse import quote

if (Path(__file__).resolve().parents[1] / ".venv" / "docling_models").is_dir():  # 同 parsing/docling.py：沒有本地模型就連網下載
    os.environ.setdefault("HF_HUB_OFFLINE", "1")

import markdown as md_lib
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from service import job_manager as jm
import pipeline

# 工作資料夾：環境變數 PARSE_ROOT；預設 Linux /tmp/parse_server、Windows 為 code/tmp/parse_server（全域規則：暫存放 code/tmp）
ROOT = Path(os.environ.get("PARSE_ROOT") or
            ("/tmp/parse_server" if os.name != "nt" else Path(__file__).resolve().parents[2] / "tmp" / "parse_server"))
WEB = Path(__file__).parent / "web" / "index.html"
MAX_UPLOAD = 100 * 1024 * 1024
API_VERSION = "1.0"

app = FastAPI(title="文件解析服務", version=API_VERSION,
              description="上傳文件 → 非同步解析 → 取回 Markdown 或 JSON。詳見 docs/解析流程技術說明.md 與 docs/API說明.md")
manager: jm.JobManager | None = None


# ================================================================ 共用：結果組裝與顯示

DISPLAY_TABLE_ROWS = 300       # 網頁上每張表格最多顯示的資料列（下載與 API 不截斷）
DISPLAY_MAX_CHARS = 400_000    # 網頁上每頁 Markdown 最多顯示的字數


def display_markdown(md: str) -> tuple[str, str]:
    """網頁顯示用：過長的表格只留前 DISPLAY_TABLE_ROWS 列、整頁過長截斷，回傳 (Markdown, 截斷說明)"""
    out, notes, rows, cut = [], [], 0, 0
    for line in md.split("\n"):
        if line.lstrip().startswith("|"):
            rows += 1
            if rows > DISPLAY_TABLE_ROWS + 2:  # +2：表頭與分隔列
                cut += 1
                continue
        else:
            if cut:
                notes.append(f"表格共 {rows - 2} 列，只顯示前 {DISPLAY_TABLE_ROWS} 列")
                out.append(f"\n（表格其餘 {cut} 列未顯示，完整內容請下載 Markdown）\n")
            rows = cut = 0
        out.append(line)
    if cut:
        notes.append(f"表格共 {rows - 2} 列，只顯示前 {DISPLAY_TABLE_ROWS} 列")
        out.append(f"\n（表格其餘 {cut} 列未顯示，完整內容請下載 Markdown）")
    text = "\n".join(out)
    if len(text) > DISPLAY_MAX_CHARS:
        text = text[:DISPLAY_MAX_CHARS] + "\n\n（內容過長，其餘未顯示，完整內容請下載 Markdown）"
        notes.append(f"內容共 {len(md):,} 字，只顯示前 {DISPLAY_MAX_CHARS:,} 字")
    return text, "；".join(dict.fromkeys(notes))


def render_md(text: str) -> str:
    """Markdown → HTML；模型輸出不可信，原始 HTML 一律跳脫（只保留 <br>）"""
    text = re.sub(r"<br\s*/?>", "\x00BR\x00", text, flags=re.I)
    text = text.replace("&", "&amp;").replace("<", "&lt;")
    out = md_lib.markdown(text, extensions=["tables", "sane_lists", "fenced_code"])
    return out.replace("\x00BR\x00", "<br>")


def page_rev(p: dict) -> str:
    """頁面內容版本：狀態或內容變了，前端才重新抓這頁"""
    return (f"{p['status']}:{len(p['markdown'])}:{len(p['preview_html'])}:"
            f"{len(p['preview_images'])}:{len(p['note'])}")


def to_result(st: dict) -> pipeline.ParseResult:
    """state.json → ParseResult（用來產生 Markdown / JSON）"""
    fields = {f for f in pipeline.PageResult.__dataclass_fields__}
    pages = [pipeline.PageResult(**{k: v for k, v in p.items() if k in fields}) for p in st.get("pages", [])]
    return pipeline.ParseResult(kind=st.get("kind", "paged"), pages=pages, preview_pages=st.get("preview_pages", 0))


def progress(st: dict) -> dict:
    """done：已結束的筆數（含失敗、未處理）；failed：其中失敗的筆數"""
    pages = st.get("pages", [])
    done = sum(1 for p in pages if p["status"] in ("done", "error", "cancelled"))
    return {"done": done, "total": len(pages), "failed": sum(1 for p in pages if p["status"] == "error")}


def get_job(jid: str) -> jm.Job:
    job = manager.get(jid)
    if job is None:
        raise HTTPException(404, "找不到這個工作（可能已刪除或超過保留時間被清除）")
    return job


# ================================================================ 網頁介面用（/api/jobs）

_render_cache: dict[str, dict[int, dict]] = {}


def snapshot(job: jm.Job) -> dict:
    """輪詢用：只有狀態與每頁摘要，不含內容（內容走 /pages/{idx}，避免每次輪詢傳好幾 MB）"""
    st = manager.state(job.id)
    pages = [{
        "idx": i, "page": p["page"], "route": p["route"], "reason": p["reason"], "status": p["status"],
        "seconds": round(p["seconds"], 1), "note": p["note"], "title": p["title"], "rev": page_rev(p),
        "preview_images": p["preview_images"], "has_preview_html": bool(p["preview_html"]),
        "verify": p.get("verify") or {},
    } for i, p in enumerate(st.get("pages", []))]
    end = job.finished or time.time()
    return {
        "id": job.id, "filename": job.filename, "status": job.status, "error": job.error,
        "stop_reason": job.stop_reason, "time_limit": jm.JOB_TIMEOUT,
        "cancel_pending": job.status == "running" and bool(job.cancel_requested),
        "mode": job.mode, "kind": st.get("kind", "paged"), "message": st.get("message", ""),
        "preview_pages": st.get("preview_pages", 0), "queue_position": manager.queue_position(job),
        "elapsed": round(end - job.started, 1) if job.started else 0, "pages": pages,
        "verify_summary": pipeline.verify_summary(st.get("pages", [])),
    }


def page_detail(job: jm.Job, idx: int) -> dict:
    """單頁內容；轉好的 HTML 依版本快取，同一版本只轉一次"""
    pages = manager.state(job.id).get("pages", [])
    if not 0 <= idx < len(pages):
        raise HTTPException(404, "沒有這一頁")
    p = pages[idx]
    rev = page_rev(p)
    cache = _render_cache.setdefault(job.id, {})
    hit = cache.get(idx)
    if hit and hit["rev"] == rev:
        return hit
    md, cut = display_markdown(p["markdown"])
    page = pipeline.PageResult(**{k: v for k, v in p.items() if k in pipeline.PageResult.__dataclass_fields__})
    detail = {"idx": idx, "rev": rev, "markdown": md, "truncated": cut, "preview_html": p["preview_html"],
              "html": render_md(md) if p["status"] == "done" else "",
              "record": pipeline.page_record(idx + 1, page, content=md)}
    cache[idx] = detail
    return detail


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index() -> str:
    return WEB.read_text(encoding="utf-8")


@app.get("/api/health", include_in_schema=False)
def health() -> dict:
    return {"ok": True, "queued": sum(1 for j in manager.jobs.values() if j.status == "queued"),
            "running": manager.running_count(), "supported": sorted(pipeline.SUPPORTED),
            "groups": [{"label": label, "suffixes": sufs} for label, sufs in pipeline.FORMAT_GROUPS]}


def check_name(name: str, mode: str) -> str:
    """檔名與 mode 檢查（不需讀檔案內容）"""
    if mode not in ("auto", "docling", "vlm"):
        raise HTTPException(400, "mode 只能是 auto / docling / vlm")
    name = Path(name or "upload").name
    if pipeline.is_lock_file(name):
        raise HTTPException(400, pipeline.LOCK_FILE_MSG)
    if Path(name).suffix.lower() not in pipeline.SUPPORTED:
        raise HTTPException(400, f"不支援的格式，請上傳：{', '.join(sorted(pipeline.SUPPORTED))}")
    return name


def submit_upload(file: UploadFile, mode: str, pid: str) -> jm.Job:
    """multipart 上傳：檔名檢查後分段寫入工作資料夾（不整份讀進記憶體）"""
    name = check_name(file.filename, mode)
    try:
        return manager.submit_stream(name, file.file, MAX_UPLOAD, mode, pid=pid)
    except ValueError as e:
        raise HTTPException(413 if "超過" in str(e) else 400, str(e))


def check_upload(name: str, data: bytes, mode: str) -> str:
    name = check_name(name, mode)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, f"檔案超過 {MAX_UPLOAD // 2**20}MB")
    if not data:
        raise HTTPException(400, "檔案是空的")
    return name


@app.post("/api/jobs", include_in_schema=False)
def create_job(file: UploadFile = File(...), mode: str = Form("auto")) -> dict:
    return {"job_id": submit_upload(file, mode, "web").id}


@app.post("/api/jobs/{jid}/cancel", include_in_schema=False)
def cancel_job(jid: str) -> dict:
    get_job(jid)
    job = manager.cancel(jid)
    return {"status": job.status, "cancel_requested": bool(job.cancel_requested)}


@app.get("/api/jobs/{jid}", include_in_schema=False)
def job_status(jid: str) -> dict:
    return snapshot(get_job(jid))


@app.get("/api/jobs/{jid}/pages/{idx}", include_in_schema=False)
def job_page(jid: str, idx: int) -> dict:
    return page_detail(get_job(jid), idx)


@app.get("/api/jobs/{jid}/preview/{n}.png", include_in_schema=False)
def preview(jid: str, n: int):
    f = manager.dir(get_job(jid).id) / "preview" / f"page_{n}.png"
    if not f.exists():
        raise HTTPException(404, "預覽尚未產生")
    return FileResponse(f, media_type="image/png")


@app.get("/api/jobs/{jid}/img/{key:path}", include_in_schema=False)
def preview_key(jid: str, key: str):
    """附件等巢狀預覽圖，key 例如 a2/page_1（只允許英數、底線、斜線）"""
    if not re.fullmatch(r"[A-Za-z0-9_]+(/[A-Za-z0-9_]+)*\.png", key):
        raise HTTPException(400, "不合法的路徑")
    f = manager.dir(get_job(jid).id) / "preview" / key
    if not f.exists():
        raise HTTPException(404, "預覽尚未產生")
    return FileResponse(f, media_type="image/png")


HIRES_DPI = 220          # 放大檢視用的頁面圖（預覽圖是 110 DPI，放大兩倍以上小字會糊）
HIRES_MAX_SIDE = 5000    # 大尺寸頁面（A0 圖面等）長邊上限
_hires_lock = threading.Lock()   # pdfium 不是 thread-safe，端點在執行緒池中並行執行


@app.get("/api/jobs/{jid}/hires/{key:path}", include_in_schema=False)
def preview_hires(jid: str, key: str):
    """放大檢視：從預覽資料夾留下的 source.pdf 即時產生高解析度頁面圖（只產生被放大的頁，產生後快取）。
    key 例如 page_3.png、a2/page_1.png；沒有 source.pdf（圖片檔、舊工作）就回原本的預覽圖"""
    m = re.fullmatch(r"((?:[A-Za-z0-9_]+/)*)page_(\d+)\.png", key)
    if not m:
        raise HTTPException(400, "不合法的路徑")
    sub = manager.dir(get_job(jid).id) / "preview" / m.group(1)
    n = int(m.group(2))
    out = sub / f"hi_page_{n}.png"
    if out.exists():
        return FileResponse(out, media_type="image/png")
    src = sub / "source.pdf"
    if not src.exists():
        lo = sub / f"page_{n}.png"
        if lo.exists():
            return FileResponse(lo, media_type="image/png")
        raise HTTPException(404, "預覽尚未產生")
    import pypdfium2 as pdfium
    with _hires_lock:
        if out.exists():   # 等鎖期間別的請求已產生
            return FileResponse(out, media_type="image/png")
        _render_hires(pdfium, src, n, sub, out)
    return FileResponse(out, media_type="image/png")


def _render_hires(pdfium, src, n: int, sub, out) -> None:
    pdf = pdfium.PdfDocument(str(src))
    try:
        if not 1 <= n <= len(pdf):
            raise HTTPException(404, "沒有這一頁")
        page = pdf[n - 1]
        w, h = page.get_size()
        scale = min(HIRES_DPI / 72, HIRES_MAX_SIDE / max(w, h))
        tmp = sub / f".hi_page_{n}.{os.getpid()}.{threading.get_ident()}.png"
        page.render(scale=scale).to_pil().convert("RGB").save(tmp)
        os.replace(tmp, out)
    finally:
        pdf.close()


def _attach(name: str) -> dict:
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"}


@app.get("/api/jobs/{jid}/markdown", include_in_schema=False)
def download(jid: str):
    job = get_job(jid)
    md = to_result(manager.state(jid)).markdown()
    return PlainTextResponse(md + "\n", media_type="text/markdown; charset=utf-8",
                             headers=_attach(Path(job.filename).stem + ".md"))


@app.get("/api/jobs/{jid}/json", include_in_schema=False)
def download_json(jid: str):
    job = get_job(jid)
    return JSONResponse(to_result(manager.state(jid)).to_json(job.filename, job.mode),
                        headers=_attach(Path(job.filename).stem + ".json"))


# ================================================================ 系統呼叫用 API（/api/v1，風格參考 Melody：POST + JSON）

class ApiError(Exception):
    def __init__(self, http: int, code: str, message: str, **extra):
        self.http, self.code, self.message, self.extra = http, code, message, extra


@app.exception_handler(ApiError)
async def _api_error(_: Request, e: ApiError):
    return JSONResponse(status_code=e.http, content={"status": "error", "error_code": e.code,
                                                     "message": e.message, **e.extra})


class ParseRequest(BaseModel):
    pid: str = Field("", description="呼叫端標示（不驗證，只用於紀錄）", examples=["km_batch"])
    file_name: str = Field(..., description="檔名（含副檔名，依副檔名決定解析方式）", examples=["規章.pdf"])
    file_bs64: str = Field(..., description="檔案內容 base64")
    mode: Literal["auto", "docling", "vlm"] = Field("auto", description="PDF 頁面分流：auto（建議）/ docling / vlm")


class JobRequest(BaseModel):
    job_id: str = Field(..., description="/api/v1/parse 回傳的 job_id")


class ResultRequest(JobRequest):
    format: Literal["md", "json"] = Field("json", description="md：整份 Markdown；json：每頁一筆的結構化結果")


def _v1_job(jid: str) -> jm.Job:
    job = manager.get(jid)
    if job is None:
        raise ApiError(404, "job_not_found", "找不到這個工作（可能已刪除或超過保留時間被清除）", job_id=jid)
    return job


def _v1_check(name: str, data: bytes, mode: str) -> str:
    try:
        return check_upload(name, data, mode)
    except HTTPException as e:
        code = {413: "file_too_large"}.get(e.status_code, "unsupported_format" if "格式" in e.detail else "bad_request")
        raise ApiError(e.status_code, code, e.detail)


def _v1_status(job: jm.Job) -> dict:
    st = manager.state(job.id)
    end = job.finished or time.time()
    return {
        "status": "ok", "job_id": job.id, "pid": job.pid, "file_name": job.filename,
        "job_status": job.status,               # queued / running / done / error / cancelled / timeout
        "finished": job.status in jm.FINISHED,
        "progress": progress(st), "message": st.get("message", ""),
        "queue_position": manager.queue_position(job),
        "elapsed_sec": round(end - job.started, 1) if job.started else 0,
        "stop_reason": job.stop_reason, "error": job.error, "error_code": job.error_code,
        **pipeline.page_issues(st.get("pages", [])),   # failed_pages / warning_pages（序號同 JSON index）
        "verify_summary": pipeline.verify_summary(st.get("pages", [])),   # 解析完整度（工作結束後才有）
        "ocr_pages": ((st.get("final") or {}).get("ocr_usage") or {}).get("azure_pages", 0),   # 送 Azure OCR 的頁數
    }


@app.post("/api/v1/parse", tags=["v1"], summary="上傳檔案（base64 放在 JSON；相容用，大檔案請改用 parse_upload）並開始解析")
def v1_parse(req: ParseRequest) -> dict:
    try:
        data = base64.b64decode(req.file_bs64, validate=True)
    except (binascii.Error, ValueError):
        raise ApiError(400, "bad_base64", "file_bs64 不是合法的 base64")
    name = _v1_check(req.file_name, data, req.mode)
    job = manager.submit(name, data, req.mode, pid=req.pid)
    return {"status": "ok", "job_id": job.id, "job_status": job.status, "queue_position": manager.queue_position(job)}


@app.post("/api/v1/parse_upload", tags=["v1"], summary="上傳檔案（multipart，建議用這個）並開始解析")
def v1_parse_upload(file: UploadFile = File(...), pid: str = Form(""),
                    mode: Literal["auto", "docling", "vlm"] = Form("auto")) -> dict:
    try:
        job = submit_upload(file, mode, pid)
    except HTTPException as e:
        code = {413: "file_too_large"}.get(e.status_code, "unsupported_format" if "格式" in e.detail else "bad_request")
        raise ApiError(e.status_code, code, e.detail)
    return {"status": "ok", "job_id": job.id, "job_status": job.status, "queue_position": manager.queue_position(job)}


@app.post("/api/v1/status", tags=["v1"], summary="查詢工作狀態與進度")
def v1_status(req: JobRequest) -> dict:
    return _v1_status(_v1_job(req.job_id))


@app.post("/api/v1/result", tags=["v1"], summary="取得解析結果（md 或 json）")
def v1_result(req: ResultRequest) -> dict:
    job = _v1_job(req.job_id)
    if job.status not in jm.FINISHED:
        raise ApiError(409, "not_finished", "工作尚未完成", job_status=job.status, progress=progress(manager.state(job.id)))
    if job.status == "error":
        raise ApiError(422, job.error_code or "parse_failed", job.error or "解析失敗", job_status=job.status)
    st = manager.state(job.id)
    res = to_result(st)
    issues = pipeline.page_issues(st.get("pages", []))
    out = {"status": "ok", "job_id": job.id, "file_name": job.filename, "job_status": job.status,
           # 取消、逾時，或有頁面解析失敗：內容不完整
           "partial": job.status != "done" or bool(issues["failed_pages"]),
           **issues,
           "stop_reason": job.stop_reason, "format": req.format, "api_version": API_VERSION}
    if req.format == "md":
        out["content"] = res.markdown()
    else:
        out["result"] = res.to_json(job.filename, job.mode)
    return out


@app.post("/api/v1/cancel", tags=["v1"], summary="取消工作（處理中的等目前步驟結束，超過寬限時間強制中止）")
def v1_cancel(req: JobRequest) -> dict:
    _v1_job(req.job_id)
    return _v1_status(manager.cancel(req.job_id))


@app.post("/api/v1/delete", tags=["v1"], summary="刪除工作與所有檔案（取完結果後請呼叫）")
def v1_delete(req: JobRequest) -> dict:
    _v1_job(req.job_id)
    manager.delete(req.job_id)
    return {"status": "ok", "job_id": req.job_id, "deleted": True}


@app.get("/api/v1/health", tags=["v1"], summary="服務狀態與支援格式")
def v1_health() -> dict:
    return {"status": "ok", "api_version": API_VERSION,
            "queued": sum(1 for j in manager.jobs.values() if j.status == "queued"),
            "running": manager.running_count(), "max_jobs": jm.MAX_JOBS,
            "job_timeout_sec": jm.JOB_TIMEOUT, "keep_hours": jm.KEEP_SECONDS / 3600,
            "max_upload_mb": MAX_UPLOAD // 2**20, "supported": sorted(pipeline.SUPPORTED)}


@app.on_event("shutdown")
def _shutdown() -> None:
    if manager is not None:
        manager.shutdown()


def main() -> None:
    global manager
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=25700)
    args = ap.parse_args()
    manager = jm.JobManager(ROOT)
    # keep-alive 預設 5 秒：用戶端剛好每 5 秒輪詢時，會拿到伺服器剛關掉的連線（RemoteDisconnected），故拉長
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", timeout_keep_alive=75)


if __name__ == "__main__":
    main()
