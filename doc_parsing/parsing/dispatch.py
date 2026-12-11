"""主入口 parse()：加密 / 鎖定檔檢查 → 依副檔名分派各格式 → 停止處理 → 解析完整度"""
import tempfile
from pathlib import Path

from domain.errors import EncryptedFileError, LOCK_FILE_MSG, _office_default_key, encryption_kind, is_lock_file
from domain.formats import ARCHIVE_SUFFIXES, EMAIL_SUFFIXES, EXCEL_SUFFIXES, GENERIC_SUFFIXES, IMAGE_SUFFIXES, PDF_SUFFIXES, PPT_SUFFIXES, SUPPORTED
from domain.result import Control, ParseResult, mark_stopped
from parsing.archive import parse_archive
from parsing.excel import parse_excel
from parsing.generic import parse_generic
from parsing.image import parse_image
from parsing.mail import parse_email
from parsing.pdf import parse_pdf
from parsing.ppt import parse_ppt
from parsing.word import parse_word


def parse(path: Path, preview_dir: Path | None = None, mode: str = "auto", workers: int = 4,
          notify=lambda: None, result: ParseResult | None = None, depth: int = 0,
          ctl: Control | None = None) -> ParseResult:
    """主入口；notify() 在進度變化時呼叫（網頁輪詢用）；ctl 控制取消與總時間上限（子文件共用）"""
    res = result or ParseResult(kind="paged")
    if ctl is not None:
        res.ctl = ctl
    suf = path.suffix.lower()
    if suf not in SUPPORTED:
        raise ValueError(f"不支援的格式：{suf}（支援 {', '.join(sorted(SUPPORTED))}）")
    if is_lock_file(path.name):
        raise ValueError(LOCK_FILE_MSG)
    kind = encryption_kind(path)
    if kind and kind != "Office 預設密碼":
        raise EncryptedFileError(kind)
    if preview_dir:
        preview_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as work:
        if kind:  # 預設密碼：解密到暫存（同檔名）再照常解析
            (Path(work) / "decrypted").mkdir()
            plain = Path(work) / "decrypted" / path.name
            if not _office_default_key(path, plain):
                raise EncryptedFileError(kind)
            path = plain
        if suf in PDF_SUFFIXES:
            res.verify_source = ("pdf", path)
            parse_pdf(path, res, preview_dir, mode, workers, notify)
        elif suf in IMAGE_SUFFIXES:
            res.verify_source = ("image", path)
            parse_image(path, res, preview_dir, workers, notify)
        elif suf in PPT_SUFFIXES:
            parse_ppt(path, res, preview_dir, workers, notify, Path(work))
        elif suf in EXCEL_SUFFIXES:
            parse_excel(path, res, workers, notify, Path(work), preview_dir, mode, depth)
        elif suf in EMAIL_SUFFIXES:
            parse_email(path, res, preview_dir, mode, workers, notify, Path(work), depth)
        elif suf in ARCHIVE_SUFFIXES:
            parse_archive(path, res, preview_dir, mode, workers, notify, Path(work), depth)
        elif suf in GENERIC_SUFFIXES:
            parse_generic(path, res, preview_dir, workers, notify, Path(work))
        else:
            parse_word(path, res, preview_dir, workers, notify, Path(work))
        if res.ctl.reason:  # 停止後還沒開始的頁面（例如排在後面的 VLM 頁）一律標成未處理
            for p in res.pages:
                if p.status in ("pending", "running"):
                    mark_stopped(p, res.ctl.reason)
            res.message = f"已停止：{res.ctl.reason}"
        try:  # 解析完整度（原檔還在暫存資料夾裡）；失敗不影響解析結果
            from quality import verify
            verify.annotate(res, *res.verify_source)
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()
    return res
