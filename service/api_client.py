"""
文件解析 API 呼叫範例（批次處理資料夾）

流程：parse_upload（上傳）→ status（輪詢）→ result（取 md 或 json）→ delete（刪除伺服器上的檔案）

用法：
  python api_client.py <檔案或資料夾> [...] -o 輸出資料夾（輸出檔名為「原檔名.md / 原檔名.json」，同名不同格式不會互蓋） [--format md|json|both] [--mode auto|docling|vlm]
                       [--pid km_batch] [--url http://10.13.60.113:25700] [--timeout 4200]

只需要 requests 套件。所有 HTTP 呼叫都有逾時；失敗的檔案會列在最後，不會中斷整批。
"""
import argparse
import json
import sys
import time
from pathlib import Path

import requests

PROXIES = {"http": None, "https": None}  # 內部服務不走代理


class ParseClient:
    def __init__(self, base_url: str = "http://10.13.60.113:25700", pid: str = "", http_timeout: float = 60):
        self.api = base_url.rstrip("/") + "/api/v1"
        self.pid = pid
        self.http_timeout = http_timeout
        self.session = requests.Session()

    def _post(self, path: str, retries: int = 0, **kw) -> dict:
        """retries：連線中斷時重試次數（只用在查詢類、重送無副作用的呼叫：status / result / cancel / delete）"""
        timeout = kw.pop("timeout", self.http_timeout)
        for attempt in range(retries + 1):
            try:
                r = self.session.post(f"{self.api}/{path}", proxies=PROXIES, timeout=timeout, **kw)
                break
            except requests.ConnectionError:
                if attempt == retries:
                    raise
                time.sleep(2 * (attempt + 1))
        try:
            data = r.json()
        except ValueError:
            r.raise_for_status()
            raise
        if r.status_code >= 400:
            raise ApiError(data.get("error_code", str(r.status_code)), data.get("message", r.text), data)
        return data

    def health(self) -> dict:
        r = self.session.get(f"{self.api}/health", proxies=PROXIES, timeout=self.http_timeout)
        r.raise_for_status()
        return r.json()

    def submit(self, path: Path, mode: str = "auto") -> str:
        """上傳檔案（multipart），回傳 job_id"""
        with open(path, "rb") as f:
            data = self._post("parse_upload", files={"file": (path.name, f)}, data={"pid": self.pid, "mode": mode},
                              timeout=max(self.http_timeout, 300))
        return data["job_id"]

    def status(self, job_id: str) -> dict:
        return self._post("status", retries=3, json={"job_id": job_id})

    def wait(self, job_id: str, timeout: float = 4200, interval: float = 3, on_progress=None) -> dict:
        """輪詢到結束（done / error / cancelled / timeout），回傳最後的狀態"""
        start = time.time()
        while True:
            st = self.status(job_id)
            if on_progress:
                on_progress(st)
            if st["finished"]:
                return st
            if time.time() - start > timeout:
                raise TimeoutError(f"等待超過 {timeout:.0f} 秒（工作仍在伺服器上，可稍後再查或取消）")
            time.sleep(interval)

    def result(self, job_id: str, fmt: str = "json") -> dict:
        return self._post("result", retries=3, json={"job_id": job_id, "format": fmt}, timeout=max(self.http_timeout, 300))

    def cancel(self, job_id: str) -> dict:
        return self._post("cancel", retries=3, json={"job_id": job_id})

    def delete(self, job_id: str) -> dict:
        return self._post("delete", retries=3, json={"job_id": job_id})


class ApiError(Exception):
    def __init__(self, code: str, message: str, body: dict):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.body = code, message, body


def process(client: ParseClient, path: Path, out: Path, formats: list[str], mode: str, wait_timeout: float) -> str:
    """處理單一檔案，回傳結果說明"""
    job_id = client.submit(path, mode)
    try:
        last = {"msg": None}

        def show(st):
            msg = f"{st['job_status']} {st['progress']['done']}/{st['progress']['total']} {st['message']}"
            if msg != last["msg"]:
                print(f"    {msg}", flush=True)
                last["msg"] = msg

        st = client.wait(job_id, timeout=wait_timeout, on_progress=show)
        if st["job_status"] == "error":
            return f"失敗：{st['error']}"
        for fmt in formats:
            res = client.result(job_id, fmt)
            if fmt == "md":
                (out / f"{path.name}.md").write_text(res["content"] + "\n", encoding="utf-8")
            else:
                (out / f"{path.name}.json").write_text(json.dumps(res["result"], ensure_ascii=False, indent=2),
                                                       encoding="utf-8")
        note = "（部分結果：" + st["stop_reason"] + "）" if st["job_status"] != "done" else ""
        if st.get("failed_pages"):
            note += f"（⚠ 第 {st['failed_pages']} 筆解析失敗，沒有內容）"
        if st.get("warning_pages"):
            note += f"（第 {st['warning_pages']} 筆可能不完整，見 JSON 的 note）"
        return f"完成 {st['progress']['total']} 筆、{st['elapsed_sec']} 秒{note}"
    except TimeoutError:
        client.cancel(job_id)
        raise
    finally:
        try:
            client.delete(job_id)  # 取完就刪，伺服器上不留文件
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    ap = argparse.ArgumentParser(description="文件解析 API 批次呼叫")
    ap.add_argument("inputs", nargs="+", help="檔案或資料夾")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--format", choices=["md", "json", "both"], default="both")
    ap.add_argument("--mode", choices=["auto", "docling", "vlm"], default="auto")
    ap.add_argument("--pid", default="api_client")
    ap.add_argument("--url", default="http://10.13.60.113:25700")
    ap.add_argument("--timeout", type=float, default=4200, help="每份檔案最多等多久（秒，含排隊；伺服器每份上限 60 分鐘）")
    args = ap.parse_args()

    client = ParseClient(args.url, args.pid)
    supported = set(client.health()["supported"])
    files = []
    for raw in args.inputs:
        p = Path(raw)
        for f in (sorted(p.rglob("*")) if p.is_dir() else [p]):
            if f.is_file() and not f.name.startswith("~$"):
                files.append(f)
    todo = [f for f in files if f.suffix.lower() in supported]
    skipped = len(files) - len(todo)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    formats = ["md", "json"] if args.format == "both" else [args.format]
    print(f"共 {len(todo)} 個檔案" + (f"（略過 {skipped} 個不支援的格式）" if skipped else ""))

    failed = []
    for i, f in enumerate(todo, 1):
        print(f"[{i}/{len(todo)}] {f}", flush=True)
        try:
            print(f"  → {process(client, f, out, formats, args.mode, args.timeout)}", flush=True)
        except Exception as e:  # noqa: BLE001
            failed.append((f, f"{type(e).__name__}: {e}"))
            print(f"  ✗ {type(e).__name__}: {e}", flush=True)
    print(f"\n完成 {len(todo) - len(failed)} 個，失敗 {len(failed)} 個")
    for f, err in failed:
        print(f"  {f}\n    {err}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
