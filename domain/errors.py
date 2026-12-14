"""加密偵測（一律不嘗試密碼）、Office 鎖定檔、給使用者看的錯誤訊息"""
import io
from pathlib import Path

import pypdfium2 as pdfium

from domain.formats import PDF_SUFFIXES


ENCRYPTED_MSG = "檔案已加密，無法解析"
OFFICE_SUFFIXES = {".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx"}
ODF_SUFFIXES = {".odt", ".ods", ".odp"}


OFFICE_DEFAULT_PASSWORD = "VelvetSweatshop"  # Excel「保護活頁簿」等功能用的內建密碼，開檔不需輸入


def _office_default_key(path: Path, out: Path | None = None) -> bool:
    """能用 Office 內建預設密碼解開就不算加密；給 out 時順便寫出解密後的檔案"""
    import msoffcrypto
    try:
        with open(path, "rb") as f:
            o = msoffcrypto.OfficeFile(f)
            o.load_key(password=OFFICE_DEFAULT_PASSWORD)
            buf = io.BytesIO()
            o.decrypt(buf)
    except Exception:  # noqa: BLE001
        return False
    if out:
        out.write_bytes(buf.getvalue())
    return True


LOCK_FILE_MSG = "這是 Office 開檔時產生的暫存鎖定檔（~$ 開頭），不是文件本身，請上傳原檔"


def is_lock_file(name: str) -> bool:
    return Path(name).name.startswith("~$")


def friendly_error(e: Exception) -> tuple[str, str] | None:
    """可預期的檔案問題 → (error_code, 給使用者看的訊息)；其他回 None（照原樣顯示例外）"""
    import zipfile
    if isinstance(e, EncryptedFileError):
        return e.code, str(e)
    name = type(e).__name__
    text = str(e)
    if isinstance(e, zipfile.BadZipFile) or name in ("InvalidFileException",) \
            or (isinstance(e, pdfium.PdfiumError) and "password" not in text.lower()) \
            or "not an OLE2" in text or "not a zip file" in text.lower():
        return "file_corrupted", f"檔案損毀或副檔名與內容不符（{name}），請確認檔案能用原本的軟體開啟"
    return None


class EncryptedFileError(Exception):
    code = "file_encrypted"

    def __init__(self, detail: str = ""):
        super().__init__(ENCRYPTED_MSG)
        self.detail = detail          # 哪一種加密（記錄用）


def encryption_kind(path: Path) -> str:
    """回傳加密類型（空字串代表沒加密或判斷不出來；判斷失敗時交給後面的流程，不誤擋）
    PDF：需要開啟密碼才算（只限制列印 / 複製的權限密碼照常解析）
    Office：OOXML 加密後是 OLE 容器（EncryptedPackage）；doc / xls / ppt 看各自的加密旗標（msoffcrypto 判斷）
    ODF：manifest.xml 有 encryption-data"""
    suf = path.suffix.lower()
    try:
        if suf in PDF_SUFFIXES:
            try:
                pdfium.PdfDocument(str(path)).close()
            except pdfium.PdfiumError as e:
                if "password" in str(e).lower():
                    return "PDF 開啟密碼"
            return ""
        if suf in OFFICE_SUFFIXES:
            import msoffcrypto
            with open(path, "rb") as f:
                if not msoffcrypto.OfficeFile(f).is_encrypted():
                    return ""
            return "Office 預設密碼" if _office_default_key(path) else "Office 文件密碼"
        if suf in ODF_SUFFIXES:
            import zipfile
            with zipfile.ZipFile(path) as z:
                return "ODF 文件密碼" if b"encryption-data" in z.read("META-INF/manifest.xml") else ""
    except Exception:  # noqa: BLE001
        return ""
    return ""
