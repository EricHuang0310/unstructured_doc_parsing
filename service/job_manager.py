"""
工作管理（API 伺服器端）：排隊、每份工作一個獨立子程序、取消 / 逾時 / 強制中止、到期清除

不使用資料庫：工作的狀態與結果都在工作資料夾（meta.json、state.json），伺服器重啟後已完成的工作仍可取回，
進行中的則標成中斷（子程序隨伺服器結束）。

設定（環境變數）：
  PARSE_MAX_JOBS     同時處理的工作數（預設 5；每份約 2.7GB 記憶體、2.1GB GPU 記憶體）
  PARSE_JOB_WORKERS  每份工作內同時處理的頁 / 圖片數（預設 4）
  PARSE_VLM_SLOTS    所有工作合計同時打到 Gemma / OCR 的請求數上限（預設 6）
  PARSE_JOB_TIMEOUT  每份工作的總時間上限，秒（預設 3600；2026-11-11 由 30 分鐘改為 60 分鐘：306 頁 PDF 同時 5 份時需 26 分鐘）
  PARSE_KILL_GRACE   取消或逾時後，等目前步驟結束的寬限時間，超過就強制中止，秒（預設 120）
  PARSE_KEEP_HOURS   完成後保留多久（未刪除時），小時（預設 24）
"""
import json
import multiprocessing
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from service.job_runner import FileSlots, run_job, write_json

FINISHED = ("done", "error", "cancelled", "timeout")


def _env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


MAX_JOBS = int(_env("PARSE_MAX_JOBS", 5))
JOB_WORKERS = int(_env("PARSE_JOB_WORKERS", 4))
VLM_SLOTS = int(_env("PARSE_VLM_SLOTS", 6))
JOB_TIMEOUT = _env("PARSE_JOB_TIMEOUT", 3600)
KILL_GRACE = _env("PARSE_KILL_GRACE", 120)
KEEP_SECONDS = _env("PARSE_KEEP_HOURS", 24) * 3600


@dataclass
class Job:
    id: str
    filename: str
    mode: str
    pid: str = ""                 # 呼叫端標示（不驗證，只用於紀錄）
    status: str = "queued"        # queued / running / done / error / cancelled / timeout
    created: float = field(default_factory=time.time)
    started: float = 0.0
    finished: float = 0.0
    stop_reason: str = ""
    error: str = ""
    error_code: str = ""          # 預期內的錯誤代碼（如 file_encrypted）；其他錯誤為空
    cancel_requested: float = 0.0  # 要求取消的時間
    forced: bool = False           # 是否被強制中止

    META = ("id", "filename", "mode", "pid", "status", "created", "started", "finished", "stop_reason", "error",
            "error_code", "cancel_requested", "forced")

    def to_meta(self) -> dict:
        return {k: getattr(self, k) for k in self.META}


class JobManager:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.ctx = multiprocessing.get_context("spawn")  # CUDA 與多執行緒環境下 fork 不安全
        self.gate = FileSlots(Path(f"{root}_vlm_slots"), VLM_SLOTS)   # 不放在 root 裡（root 底下都當工作資料夾）
        self.jobs: dict[str, Job] = {}
        self.procs: dict[str, multiprocessing.Process] = {}
        self.lock = threading.RLock()
        self._state_cache: dict[str, tuple[tuple[int, int], dict]] = {}
        self._recover()
        threading.Thread(target=self._loop, daemon=True).start()

    # ------------------------------------------------------------ 路徑與保存

    def dir(self, jid: str) -> Path:
        return self.root / jid

    def input_path(self, job: Job) -> Path:
        return self.dir(job.id) / "input" / job.filename

    def _save(self, job: Job) -> None:
        write_json(self.dir(job.id) / "meta.json", job.to_meta())

    def _recover(self) -> None:
        """伺服器重啟：從工作資料夾讀回工作；之前排隊中或處理中的標成中斷"""
        for d in self.root.iterdir() if self.root.exists() else []:
            meta = d / "meta.json"
            if not meta.exists():
                continue
            try:
                m = json.loads(meta.read_text(encoding="utf-8"))
                job = Job(**{k: m[k] for k in Job.META if k in m})
            except Exception:  # noqa: BLE001
                continue
            if job.status not in FINISHED:
                job.status, job.finished = "error", time.time()
                job.error = "伺服器重啟，工作中斷，請重新送出"
                self._save(job)
            self.jobs[job.id] = job

    # ------------------------------------------------------------ 對外操作

    def submit(self, filename: str, data: bytes, mode: str = "auto", pid: str = "") -> Job:
        jid = uuid.uuid4().hex
        job = Job(id=jid, filename=filename, mode=mode, pid=pid)
        (self.dir(jid) / "input").mkdir(parents=True)
        self.input_path(job).write_bytes(data)
        with self.lock:
            self.jobs[jid] = job
            self._save(job)
        return job

    def submit_stream(self, filename: str, fileobj, max_bytes: int, mode: str = "auto", pid: str = "") -> Job:
        """multipart 上傳：分段寫入工作資料夾，不把整份檔案讀進記憶體；超過 max_bytes 或空檔案時拋 ValueError"""
        jid = uuid.uuid4().hex
        job = Job(id=jid, filename=filename, mode=mode, pid=pid)
        (self.dir(jid) / "input").mkdir(parents=True)
        size = 0
        try:
            with open(self.input_path(job), "wb") as out:
                while chunk := fileobj.read(1 << 20):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError(f"檔案超過 {max_bytes // 2**20}MB")
                    out.write(chunk)
            if size == 0:
                raise ValueError("檔案是空的")
        except Exception:
            shutil.rmtree(self.dir(jid), ignore_errors=True)
            raise
        with self.lock:
            self.jobs[jid] = job
            self._save(job)
        return job

    def get(self, jid: str) -> Job | None:
        return self.jobs.get(jid)

    def queue_position(self, job: Job) -> int:
        """前面還有幾份在排隊（不含正在處理的）"""
        if job.status != "queued":
            return 0
        with self.lock:
            return sum(1 for j in self.jobs.values() if j.status == "queued" and j.created < job.created)

    def cancel(self, jid: str, reason: str = "使用者取消") -> Job:
        with self.lock:
            job = self.jobs[jid]
            if job.status == "queued":
                job.status, job.stop_reason, job.finished = "cancelled", f"{reason}（尚未開始）", time.time()
                self._save(job)
            elif job.status == "running" and not job.cancel_requested:
                job.cancel_requested = time.time()
                (self.dir(jid) / "cancel").write_text(reason, encoding="utf-8")
                self._save(job)
            return job

    def delete(self, jid: str) -> None:
        """刪除工作與所有檔案；處理中的先強制中止"""
        with self.lock:
            job = self.jobs.pop(jid, None)
            proc = self.procs.pop(jid, None)
        if proc is not None and proc.is_alive():
            self._kill(jid, proc)
        if job is not None or self.dir(jid).exists():
            shutil.rmtree(self.dir(jid), ignore_errors=True)
        self._state_cache.pop(jid, None)

    def state(self, jid: str) -> dict:
        """子程序寫的 state.json（快取）。
        快取鍵 = (修改時間 ns, inode)：Linux 的修改時間只有幾毫秒精度（實測連續寫 2000 次有 1943 次與前次相同），
        只看修改時間會讀到舊內容；子程序每次都「寫暫存檔再 os.replace」，inode 一定不同。
        2026-11-17：作服批次 1-2-14 本行支票.pdf 因此讀不到 final，被誤判「解析子程序異常結束（exit code 0）」"""
        f = self.dir(jid) / "state.json"
        try:
            st = f.stat()
            mtime = (st.st_mtime_ns, st.st_ino, st.st_size)   # Windows（NTFS）檔案編號會很快重複使用，再加大小（2026-11-27）
        except FileNotFoundError:
            return {"kind": "paged", "message": "", "preview_pages": 0, "pages": [], "final": None}
        hit = self._state_cache.get(jid)
        if hit and hit[0] == mtime:
            return hit[1]
        data = None
        for _ in range(5):   # Windows：檔案剛被取代、或被防毒 / 索引服務開著時會暫時讀不到，稍等重試（2026-11-27）
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                break
            except (json.JSONDecodeError, OSError):
                time.sleep(0.01)
        if data is None:
            return hit[1] if hit else {"kind": "paged", "message": "", "preview_pages": 0, "pages": [], "final": None}
        self._state_cache[jid] = (mtime, data)
        return data

    def running_count(self) -> int:
        return sum(1 for j in self.jobs.values() if j.status == "running")

    # ------------------------------------------------------------ 排程迴圈

    def _loop(self) -> None:
        last_cleanup = 0.0
        while True:
            try:
                self._tick()
                if time.time() - last_cleanup > 600:
                    self._cleanup()
                    last_cleanup = time.time()
            except Exception as e:  # noqa: BLE001
                print(f"[job_manager] {type(e).__name__}: {e}", flush=True)
            time.sleep(0.5)

    def _tick(self) -> None:
        now = time.time()
        with self.lock:
            # 1) 檢查處理中的
            for jid, proc in list(self.procs.items()):
                job = self.jobs.get(jid)
                if job is None:
                    continue
                if not proc.is_alive():
                    self._finish(job, proc.exitcode)
                    self.procs.pop(jid, None)
                    continue
                deadline = job.started + JOB_TIMEOUT + KILL_GRACE
                if job.cancel_requested and now > job.cancel_requested + KILL_GRACE:
                    self._kill(jid, proc)
                    self._finish(job, None, forced=("cancelled", "使用者取消（強制中止）"))
                    self.procs.pop(jid, None)
                elif now > deadline:
                    self._kill(jid, proc)
                    self._finish(job, None, forced=("timeout", f"超過工作時間上限（{JOB_TIMEOUT / 60:g} 分鐘，強制中止）"))
                    self.procs.pop(jid, None)
            # 2) 啟動排隊中的（先到先處理）
            queued = sorted((j for j in self.jobs.values() if j.status == "queued"), key=lambda j: j.created)
            for job in queued[:max(0, MAX_JOBS - self.running_count())]:
                self._start(job)

    def _start(self, job: Job) -> None:
        job.status, job.started = "running", time.time()
        self._save(job)
        proc = self.ctx.Process(
            target=run_job, name=f"parse-{job.id[:8]}",
            args=(str(self.dir(job.id)), str(self.input_path(job)), job.mode, JOB_WORKERS, JOB_TIMEOUT, self.gate))
        proc.start()
        self.procs[job.id] = proc

    def _kill(self, jid: str, proc) -> None:
        """強制中止：子程序整組，加上它啟動的 LibreOffice / 7z 程序群組"""
        pgids = []
        try:
            pgids = [int(x) for x in (self.dir(jid) / "pgids").read_text().split()]
        except (OSError, ValueError):
            pass
        from conversion.proc_util import kill_tree
        for pg in [proc.pid, *pgids]:
            kill_tree(pg)
        proc.join(timeout=5)

    def _finish(self, job: Job, exitcode, forced: tuple[str, str] | None = None) -> None:
        """依子程序寫的 final 決定結果；強制中止或子程序異常結束時，未完成的頁標成未處理"""
        self._state_cache.pop(job.id, None)  # 子程序已結束：一定重讀檔案，不用快取
        st = self.state(job.id)
        final = st.get("final")
        if forced:
            job.status, job.stop_reason, job.forced = forced[0], forced[1], True
        elif final:
            job.status = final["status"]
            job.stop_reason = final.get("stop_reason", "")
            job.error = final.get("error", "")
            job.error_code = final.get("error_code", "")
        else:
            job.status = "error"
            job.error = f"解析子程序異常結束（exit code {exitcode}），可能是記憶體不足或程式錯誤"
        if forced or not final:
            reason = job.stop_reason or job.error
            for p in st.get("pages", []):
                if p.get("status") in ("pending", "running"):
                    p["status"] = "cancelled"
                    p["note"] = "、".join(x for x in [p.get("note", ""), f"未處理：{reason}"] if x)
            st["final"] = {"status": job.status, "stop_reason": job.stop_reason, "error": job.error}
            st["message"] = ""
            write_json(self.dir(job.id) / "state.json", st)
            self._state_cache.pop(job.id, None)
        job.finished = time.time()
        self._save(job)

    def shutdown(self) -> None:
        """伺服器關閉：處理中的工作強制中止並標成中斷"""
        with self.lock:
            for jid, proc in list(self.procs.items()):
                job = self.jobs.get(jid)
                if proc.is_alive():
                    self._kill(jid, proc)
                if job is not None:
                    self._finish(job, None, forced=("error", "伺服器關閉，工作中斷"))
                    job.error = job.error or "伺服器關閉，工作中斷，請重新送出"
                    self._save(job)
                self.procs.pop(jid, None)

    def _cleanup(self) -> None:
        """完成超過保留時間的工作刪除；沒有 meta 的殘留資料夾也清掉"""
        now = time.time()
        with self.lock:
            expired = [j.id for j in self.jobs.values() if j.status in FINISHED and now - j.finished > KEEP_SECONDS]
        for jid in expired:
            self.delete(jid)
        for d in self.root.iterdir():
            if d.is_dir() and d.name not in self.jobs and now - d.stat().st_mtime > KEEP_SECONDS:
                shutil.rmtree(d, ignore_errors=True)
