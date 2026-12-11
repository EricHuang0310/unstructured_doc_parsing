"""
工作子程序：執行一份文件的解析，進度與結果寫到工作資料夾（由 job_manager 以 multiprocessing spawn 啟動）

工作資料夾：
  input/<檔名>   上傳的檔案
  preview/       網頁預覽圖
  state.json     進度與結果（每秒最多寫一次；結束時寫入 final）
  cancel         存在時代表要停止（內容為原因）；由 job_manager 建立
  pgids          外部程式（LibreOffice、7z）的程序群組，強制中止時一併結束
"""
import dataclasses
import json
import os
import signal
import threading
import time
import traceback
from pathlib import Path


class FileSlots:
    """跨程序的並行上限（同時打到 Gemma / OCR 的請求數）：N 個 slot 檔案，用 fcntl.flock 搶。
    原本用 multiprocessing.BoundedSemaphore：工作被強制中止（SIGKILL）時若正持有名額，名額永遠不會還，
    漏滿之後所有工作都卡在等名額（2026-11-18：93 次強制中止後全部卡死）。flock 由核心在程序結束時自動釋放，不會漏。
    只存資料夾與數量，可以 pickle 傳給 spawn 的子程序；同一程序內不同執行緒各自 open，彼此也會互斥。"""

    def __init__(self, directory: Path, n: int):
        self.directory, self.n = Path(directory), max(1, int(n))
        self.directory.mkdir(parents=True, exist_ok=True)

    def slot(self):
        import contextlib
        if os.name == "nt":
            # Windows（2026-11-27 起本機開發）：msvcrt 檔案區段鎖，同樣由系統在程序結束時釋放
            import msvcrt

            def lock(fd):
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

            def unlock(fd):
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def lock(fd):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def unlock(fd):
                fcntl.flock(fd, fcntl.LOCK_UN)

        @contextlib.contextmanager
        def held():
            while True:
                for i in range(self.n):
                    fd = os.open(self.directory / f"slot_{i}", os.O_RDWR | os.O_CREAT, 0o644)
                    try:
                        lock(fd)
                    except OSError:   # 被佔用（Linux：BlockingIOError；Windows：PermissionError 等）
                        os.close(fd)
                        continue
                    try:
                        yield i
                    finally:
                        unlock(fd)
                        os.close(fd)
                    return
                time.sleep(0.2)
        return held()


def write_json(path: Path, data: dict) -> None:
    """先寫暫存檔再改名，讀取端不會讀到寫一半的內容。
    Windows：目標檔正被讀取（或被防毒、索引服務開著）時 os.replace 會 PermissionError，稍等重試（2026-11-27）"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    for i in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 49:
                raise
            time.sleep(0.02)


def snapshot(res, final: dict | None = None) -> dict:
    pages = []
    for p in list(res.pages):
        d = dataclasses.asdict(p)
        pages.append(d)
    return {"kind": res.kind, "message": res.message, "preview_pages": res.preview_pages,
            "pages": pages, "final": final, "updated": time.time()}


def _watch_parent(job: Path) -> None:
    """API 伺服器消失（例如被 kill -9）時自行結束，連同啟動的 LibreOffice / 7z，避免變成孤兒程序。
    Linux：父程序結束後 getppid 會變；Windows：getppid 不會變，改看 multiprocessing 的父程序是否還在"""
    import multiprocessing

    from conversion.proc_util import kill_tree
    parent = os.getppid()
    mp_parent = multiprocessing.parent_process()

    def gone() -> bool:
        if os.name == "nt":
            return mp_parent is not None and not mp_parent.is_alive()
        return os.getppid() != parent

    def loop():
        while True:
            time.sleep(2)
            if gone():
                try:
                    for pg in (job / "pgids").read_text().split():
                        kill_tree(pg)
                except OSError:
                    pass
                if os.name == "nt":
                    kill_tree(os.getpid())    # 自己與底下的程序
                    os._exit(1)
                os.killpg(0, signal.SIGKILL)
    threading.Thread(target=loop, daemon=True).start()


def _log_usage(job: Path, file_path: str, final: dict) -> None:
    """Azure OCR 用量逐筆記在工作根目錄的 azure_usage.csv（日期、工作、檔名、頁數、失敗數）；工作資料夾刪除後仍保留"""
    u = final.get("ocr_usage") or {}
    if not u.get("azure_pages"):
        return
    try:
        import datetime
        line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S},{job.name},{Path(file_path).name.replace(',', '，')},{u['azure_pages']},{u.get('azure_failed', 0)}\n"
        with open(job.parent / "azure_usage.csv", "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def run_job(job_dir: str, file_path: str, mode: str, workers: int, timeout: float, gate) -> None:
    """子程序進入點"""
    if hasattr(os, "setsid"):
        os.setsid()  # 自成程序群組：job_manager 強制中止時整組結束（Windows 改用 taskkill /T 依父子關係結束）
    job = Path(job_dir)
    _watch_parent(job)
    if (Path(__file__).resolve().parents[1] / ".venv" / "docling_models").is_dir():  # 同 parsing/docling.py
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ["PARSE_PGID_FILE"] = str(job / "pgids")

    import pipeline
    from inference import vlm_common

    vlm_common.set_gate(gate)
    cancel_flag = job / "cancel"

    class FileControl(pipeline.Control):
        """除了總時間上限，也檢查 cancel 旗標檔（取消由 API 伺服器建立該檔）"""

        def stopped(self) -> str:
            if not self.reason and cancel_flag.exists():
                self.reason = cancel_flag.read_text(encoding="utf-8").strip() or "使用者取消"
            return super().stopped()

    res = pipeline.ParseResult(kind="paged")
    res.ctl = FileControl(timeout=timeout or None)
    state_file = job / "state.json"
    lock = threading.Lock()
    dirty = threading.Event()
    done = threading.Event()

    def flush() -> None:
        with lock:
            # 結束後不再寫進度：flusher 可能剛通過 done 檢查、等鎖時主執行緒已寫入 final，
            # 這時再寫一次沒有 final 的快照會蓋掉結果 → 管理端判定「子程序異常結束（exit code 0）」
            # （2026-11-18 作服批次「保險商品送件說明書」）
            if not done.is_set():
                write_json(state_file, snapshot(res))

    def flusher() -> None:  # 進度有變動就最多每秒寫一次（notify 會從多個執行緒呼叫）
        while not done.is_set():
            if dirty.wait(1.0):
                dirty.clear()
                try:
                    flush()
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(1.0)

    threading.Thread(target=flusher, daemon=True).start()
    flush()
    try:
        pipeline.parse(Path(file_path), preview_dir=job / "preview", mode=mode, workers=workers,
                       notify=dirty.set, result=res)
        reason = res.ctl.reason
        if not reason:
            final = {"status": "done"}
        elif cancel_flag.exists():
            final = {"status": "cancelled", "stop_reason": reason}
        else:
            final = {"status": "timeout", "stop_reason": reason}
    except Exception as e:  # noqa: BLE001
        known = pipeline.friendly_error(e)  # 加密、檔案損毀等可預期的問題：訊息直接給使用者看
        if known:
            final = {"status": "error", "error": known[1], "error_code": known[0],
                     "detail": getattr(e, "detail", "") or f"{type(e).__name__}: {e}"[:300]}
        else:
            final = {"status": "error", "error": f"{type(e).__name__}: {e}",
                     "traceback": traceback.format_exc(limit=8)}
    final["ocr_usage"] = vlm_common.usage()   # 送 Azure OCR 的頁數（計費對帳）
    _log_usage(job, file_path, final)
    done.set()
    with lock:
        write_json(state_file, snapshot(res, final=final))
