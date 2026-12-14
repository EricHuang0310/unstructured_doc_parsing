"""LibreOffice 轉檔（逾時連同 soffice.bin 一起結束）"""
import shutil
import tempfile
from pathlib import Path




SOFFICE = shutil.which("soffice") or shutil.which("libreoffice")
SOFFICE_TIMEOUT = 300   # LibreOffice 單次轉檔上限（秒）；逾時連同 soffice.bin 一起結束


def soffice_convert(src: Path, fmt: str, outdir: Path, timeout: float = SOFFICE_TIMEOUT) -> Path:
    """LibreOffice headless 轉檔；每次用獨立 profile，避免平行執行互鎖"""
    if not SOFFICE:
        raise RuntimeError("找不到 LibreOffice（soffice）")
    from conversion.proc_util import run_killable
    with tempfile.TemporaryDirectory() as prof:
        run_killable([SOFFICE, f"-env:UserInstallation={Path(prof).as_uri()}", "--headless", "--norestore",
                      "--convert-to", fmt, "--outdir", str(outdir), str(src)],
                     timeout=timeout, name="LibreOffice 轉檔")
    ext = fmt.split(":")[0]
    out = outdir / f"{src.stem}.{ext}"
    if not out.exists():
        raise RuntimeError(f"LibreOffice 轉 {ext} 失敗：{src.name}")
    return out
